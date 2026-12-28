"""Run a command or interactive shell with native traffic and real-address DNS."""
import argparse
import contextlib
import ipaddress
import json
import os
from pathlib import Path
import pwd
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
import dns_policy
import policy_state
from run_excluded import excluded
def settings(policy):
    return policy_state.read(Path(policy["state"]) / "dns.json", policy["upstreams"])
def parse_server(value, known):
    defaults = {"https": 443, "tls": 853, "tcp": 53, "udp": 53}
    scheme, sep, loc = value.partition("://")
    scheme, loc = (scheme, loc) if sep else ("udp", value)
    with contextlib.suppress(ValueError):
        loc = f"[{ipaddress.IPv6Address(loc)}]" if ":" in loc else loc
    url = urlsplit(f"{scheme}://{loc}")
    host, port = url.hostname, url.port or defaults.get(scheme, 0)
    if (scheme not in defaults or not host or url.username is not None or url.fragment
            or url.port == 0 or (scheme != "https" and (url.path or url.query))):
        raise ValueError("expected a DNS IP address or an https, tls, udp or tcp upstream")
    server = {"protocol": scheme, "port": port, "serverName": host}
    if scheme == "https":
        server["path"] = (url.path or "/dns-query") + ("?" + url.query if url.query else "")
    try:
        addr = str(ipaddress.ip_address(host))
        hit = next((e for e in known if (e["address"], e["port"], e["protocol"]) == (addr, port, scheme)), None)
        return server | {"address": addr, "serverName": hit["serverName"] if hit else host}
    except ValueError:
        hit = next((e for e in known if (e.get("serverName", "").lower(), e["port"], e["protocol"]) == (host, port, scheme)), None)
        if not hit:
            raise ValueError("DNS upstream must use a numeric IP address or a configured catalog host") from None
        return server | {"address": hit["address"], "serverName": hit["serverName"]}
def resolver_config(policy, address, upstreams, ca_store=None, port=53):
    if not upstreams:
        raise ValueError("at least one DNS upstream is required")
    ca_store = ca_store or ("/etc/ssl/certs/ca-certificates.crt" if Path("/etc/ssl/certs/ca-certificates.crt").is_file() else policy["caStore"])
    servers = [dns_policy.server_options("direct", f"dns-direct-{i}", i + 1, s, dns_policy.endpoint(s["address"], s["port"]), ca_store)
               for i, v in enumerate(upstreams) for s in (parse_server(v, policy["knownUpstreams"]),)]
    lines = [f"setLocal({dns_policy.lua(dns_policy.endpoint(address, port))})", "setACL({'0.0.0.0/0'})", "setSecurityPollSuffix('')",
             "setRingBuffersSize(0)", "setUDPTimeout(2)", dns_policy.POOL_RULES, *dns_policy.render_pool("direct", servers),
             "addAction(EDNSOptionRule(8), RCodeAction(DNSRCode.REFUSED))"]
    if policy["tailnet"]:
        lines += ['newServer({address="100.100.100.100:53", name="dns-tailnet", pool="tailnet", healthCheckMode="up"})',
                  'addAction(SuffixMatchNodeRule({"ts.net"}), PoolAction("tailnet"))']
    return "\n".join([*lines, 'routeReal(AllRule(), "direct")']) + "\n"
def wait_command(proc):
    prev = {s: signal.signal(s, signal.SIG_IGN if s in (signal.SIGINT, signal.SIGQUIT) else lambda g, _: proc.send_signal(g))
            for s in (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP)}
    try:
        return rc if (rc := proc.wait()) >= 0 else 128 - rc
    finally:
        for s, h in prev.items():
            signal.signal(s, h)
def main():
    policy_path, args = sys.argv[1], sys.argv[2:]
    policy = json.loads(Path(policy_path).read_text())
    state, addr = Path(policy["state"]), policy["address"]
    if args == ["--serve"] or args[:1] == ["--privileged"]:
        if os.geteuid() != 0 or not excluded(Path("/proc/self/cgroup").read_text()):
            raise RuntimeError("Mullvad process exclusion is not available")
    if args == ["--serve"]:
        if not (state / "context.json").exists():
            policy_state.save(state / "context.json", {}, public=True)
        acct, conf = pwd.getpwnam(policy["user"]), state / "dnsdist.conf"
        conf.write_text(resolver_config(policy, addr, settings(policy)))
        os.chown(conf, 0, acct.pw_gid)
        conf.chmod(0o640)
        with subprocess.Popen([policy["setpriv"], f"--reuid={acct.pw_uid}", f"--regid={acct.pw_gid}", "--clear-groups",
                               "--pdeathsig=TERM", "--inh-caps=-all,+net_bind_service", "--ambient-caps=-all,+net_bind_service",
                               "--bounding-set=-all,+net_bind_service", policy["dnsdist"], "--supervised", "--disable-syslog", "-C", str(conf)]) as proc:
            try:
                deadline = time.monotonic() + 10
                while proc.poll() is None and time.monotonic() < deadline:
                    with contextlib.suppress(OSError):
                        socket.create_connection((addr, 53), timeout=0.1).close()
                        if notify := os.environ.get("NOTIFY_SOCKET"):
                            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as ch:
                                ch.sendto(b"READY=1", "\0" + notify[1:] if notify.startswith("@") else notify)
                        return wait_command(proc)
                    time.sleep(0.05)
                raise RuntimeError("DNS resolver did not start")
            finally:
                if proc.poll() is None:
                    proc.terminate()
    if args[:1] == ["--privileged"]:
        uid = int(v) if (v := os.environ.get("SUDO_UID") or os.environ.get("PKEXEC_UID")) is not None else 0
        with open(args[1], encoding="utf-8") as handle:
            if os.fstat(handle.fileno()).st_uid != uid:
                raise RuntimeError("request owner differs from the calling user")
            req = json.load(handle)
        if req["action"] != "run":
            with policy_state.locked(state / "dns.lock"):
                path = state / "dns.json"
                if req["action"] != "show":
                    old, desired = policy_state.read(path), (req["dns"] if req["action"] == "set" else policy["upstreams"])
                    with tempfile.NamedTemporaryFile("w", prefix="check-", suffix=".conf", dir=state) as tmp:
                        tmp.write(resolver_config(policy, addr, desired))
                        tmp.flush()
                        subprocess.run([policy["dnsdist"], "--check-config", "-C", tmp.name], check=True, capture_output=True)
                    policy_state.save(path, desired) if req["action"] == "set" else path.unlink(missing_ok=True)
                    try:
                        subprocess.run([policy["systemctl"], "restart", "site-network-exclude-dns"], check=True)
                        socket.create_connection((addr, 53), timeout=5).close()
                    except (OSError, subprocess.CalledProcessError):
                        path.unlink(missing_ok=True) if old is None else policy_state.save(path, old)
                        subprocess.run([policy["systemctl"], "restart", "site-network-exclude-dns"], check=False)
                        raise RuntimeError("DNS update failed; restored the previous settings")
                print("DNS source: " + ("current boot" if path.exists() else "system defaults") + "\n" + "\n".join(settings(policy)))
            return 0
        with tempfile.TemporaryDirectory(prefix="session-", dir=state) as name:
            d, acct = Path(name), pwd.getpwuid(uid)
            d.chmod(0o711)
            os.unshare(os.CLONE_NEWNS)
            subprocess.run([policy["mount"], "--make-rprivate", "/"], check=True)
            opts = [ln for ln in Path("/etc/resolv.conf").read_text().splitlines() if ln.split()[:1] in (["search"], ["domain"], ["options"])]
            (d / "resolv.conf").write_text("\n".join([f"nameserver {addr}", *opts]) + "\n")
            (d / "nsswitch.conf").write_text("\n".join("hosts: files dns" if ln.lstrip().startswith("hosts:") else ln for ln in Path("/etc/nsswitch.conf").read_text().splitlines()) + "\n")
            policy_state.save(d / "context.json", {"uid": uid, "address": addr}, public=True)
            mounts = [(d / "resolv.conf", "/etc/resolv.conf"), (d / "nsswitch.conf", "/etc/nsswitch.conf"), (d / "context.json", f"{state}/context.json")]
            if Path("/run/nscd").exists():
                (d / "nscd").mkdir(mode=0o755)
                mounts.append((d / "nscd", "/run/nscd"))
            for src, dst in mounts:
                if src.is_file():
                    src.chmod(0o644)
                subprocess.run([policy["mount"], "--bind", str(src), dst], check=True)
                subprocess.run([policy["mount"], "-o", "remount,bind,ro", dst], check=True)
            return wait_command(subprocess.Popen(req["command"], cwd=req["cwd"], env=req["environment"], user=uid, group=acct.pw_gid, extra_groups=os.getgrouplist(acct.pw_name, acct.pw_gid)))
    parser = argparse.ArgumentParser(prog="net direct", description=__doc__, epilog="Shared DNS: net direct dns {show,reset,set SERVER...}")
    if args[:1] == ["dns"]:
        parser.prog = "net direct dns"
        parser.add_argument("action", nargs="?", default="show", choices=["show", "reset", "set"])
        parser.add_argument("servers", nargs="*")
        parsed = parser.parse_args(args[1:])
        if (parsed.action == "set") != bool(parsed.servers):
            parser.error("dns set requires one or more servers; show/reset take no servers")
        try:
            for s in parsed.servers:
                parse_server(s, policy["knownUpstreams"])
        except ValueError as err:
            parser.error(str(err))
        request = {"action": parsed.action, "dns": parsed.servers}
    else:
        parser.add_argument("command", nargs=argparse.REMAINDER)
        cmd = parser.parse_args(args).command
        cmd = (cmd[1:] if cmd[:1] == ["--"] else cmd) or [os.environ.get("SHELL") or pwd.getpwuid(os.getuid()).pw_shell, "-i"]
        if policy_state.read(state / "context.json", {}).get("uid") == os.getuid() and excluded(Path("/proc/self/cgroup").read_text()):
            os.execvpe(cmd[0], cmd, os.environ)
        request = {"action": "run", "command": cmd, "cwd": os.getcwd(), "environment": dict(os.environ)}
    gui, pkexec = bool(os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")), policy.get("pkexec", "/run/wrappers/bin/pkexec")
    with tempfile.NamedTemporaryFile("w", prefix="net-direct-", suffix=".json", dir=os.environ.get("XDG_RUNTIME_DIR") if os.geteuid() else None) as req:
        req.write(json.dumps(request))
        req.flush()
        cmd = [policy["exclude"], policy["python"], "-Es", __file__, policy_path, "--privileged", req.name]
        env = {k: v for k, v in os.environ.items() if k not in {"SUDO_UID", "SUDO_GID", "PKEXEC_UID"}} if not os.geteuid() else None
        if os.geteuid():
            elev = ([policy["sudo"], "--"] if sys.stdin.isatty() else
                    [policy["sudo"], "-n", "--"] if not subprocess.run([policy["sudo"], "-n", "true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode else
                    [pkexec] if gui and Path(pkexec).is_file() else None)
            if not elev:
                msg = "Authentication requires a terminal (sudo) or an active desktop Polkit agent."
                if gui and policy.get("notifySend"):
                    subprocess.run([policy["notifySend"], "-u", "critical", "net direct", msg], check=False)
                raise RuntimeError(msg)
            cmd = [*elev, *cmd]
        return wait_command(subprocess.Popen(cmd, env=env))
if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"net direct: {error}", file=sys.stderr)
        sys.exit(1)
