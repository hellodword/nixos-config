"""Run a command or interactive shell with native traffic and real-address DNS."""
import argparse
import contextlib
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import pwd
import secrets
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

import boot_veto
import dns_policy

from run_excluded import excluded


def write_json(path, value, mode=0o600):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
        candidate = Path(handle.name)
        try:
            json.dump(value, handle)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            os.replace(candidate, path)
        except BaseException:
            candidate.unlink(missing_ok=True)
            raise


def settings(policy):
    path = Path(policy["state"]) / "dns.json"
    return json.loads(path.read_text()) if path.exists() else policy["upstreams"]


def parse_server(value, known):
    defaults = {"https": 443, "tls": 853, "tcp": 53, "udp": 53}
    scheme, separator, location = value.partition("://")
    if not separator:
        scheme, location = "udp", value
    try:
        ip = ipaddress.ip_address(location)
    except ValueError:
        pass
    else:
        if ip.version == 6:
            location = f"[{ip}]"
    url = urlsplit(f"{scheme}://{location}")
    host = url.hostname
    if (scheme not in defaults or not host or url.username is not None or url.fragment
            or url.port == 0 or (scheme != "https" and (url.path or url.query))):
        raise ValueError("expected a DNS IP address or an https, tls, udp or tcp upstream")
    port = url.port or defaults[scheme]
    server = {"protocol": scheme, "port": port, "serverName": host}
    if scheme == "https":
        server["path"] = (url.path or "/dns-query") + ("?" + url.query if url.query else "")
    try:
        server["address"] = str(ipaddress.ip_address(host))
    except ValueError:
        if scheme not in {"https", "tls"}:
            raise ValueError("plain DNS requires a numeric IP address") from None
    else:
        for entry in known:
            if (entry["address"], entry["port"], entry["protocol"]) == (server["address"], port, scheme):
                server["serverName"] = entry["serverName"]
                break
    return server


def bootstrap_query(policy, server, query, ca_store):
    address, port = server["address"], server["port"]
    protocol = server["protocol"]
    if protocol == "udp":
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        with socket.socket(family, socket.SOCK_DGRAM) as udp:
            udp.settimeout(1)
            udp.connect((address, port))
            udp.send(query)
            try:
                wire = udp.recv(4096)
            except TimeoutError:
                pass
            else:
                if len(wire) >= 12 and not wire[2] & 2:
                    return wire
        # Retry a truncated or unanswered datagram over TCP.
    if protocol == "https":
        name = server["serverName"]
        host = dns_policy.endpoint(name, port)
        address = f"[{address}]" if ":" in address else address
        return subprocess.run([
            policy["curl"], "-q", "--fail", "--silent", "--max-time", "2", "--noproxy", "*",
            "--cacert", ca_store, "--resolve", f"{host}:{address}",
            "--header", "Content-Type: application/dns-message", "--header", "Accept: application/dns-message",
            "--data-binary", "@-", f"https://{host}{server['path']}",
        ], input=query, capture_output=True, check=True, timeout=3).stdout
    with contextlib.ExitStack() as stack:
        conn = stack.enter_context(socket.create_connection((address, port), timeout=2))
        if protocol == "tls":
            context = ssl.create_default_context(cafile=ca_store)
            conn = stack.enter_context(context.wrap_socket(conn, server_hostname=server["serverName"]))
        conn.sendall(struct.pack("!H", len(query)) + query)
        size = int.from_bytes(boot_veto._recv_exact(conn, 2), "big")
        return boot_veto._recv_exact(conn, size)


def bootstrap_address(policy, host, ca_store):
    if not policy["bootstrap"]:
        return socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)[0][4][0]
    for value in policy["bootstrap"]:
        server = parse_server(value, policy["knownUpstreams"])
        if "address" not in server:
            raise ValueError("DNS bootstrap must use a numeric IP address")
        txid, query = boot_veto.build_dns_query(host)
        try:
            wire = bootstrap_query(policy, server, query, ca_store)
        except (OSError, subprocess.SubprocessError):
            continue
        if (not boot_veto.validate_dns_reply(wire, txid) or wire[4:6] != query[4:6]
                or wire[12:len(query)].lower() != query[12:].lower()):
            continue
        offset = len(query)
        for _ in range(int.from_bytes(wire[6:8], "big")):
            offset = boot_veto._skip_dns_name(wire, offset)
            kind, category, _, size = struct.unpack_from("!HHIH", wire, offset)
            offset += 10
            if (kind, category, size) == (1, 1, 4):
                return socket.inet_ntoa(wire[offset:offset + size])
            offset += size
    raise ValueError("no DNS bootstrap server returned an address")


def resolver_config(policy, address, upstreams, ca_store, port=53):
    if not upstreams:
        raise ValueError("at least one DNS upstream is required")
    servers = []
    resolved = {}
    for index, value in enumerate(upstreams):
        server = parse_server(value, policy["knownUpstreams"])
        if "address" not in server:
            host = server["serverName"]
            if host not in resolved:
                resolved[host] = bootstrap_address(policy, host, ca_store)
            server["address"] = resolved[host]
        target = dns_policy.endpoint(server["address"], server["port"])
        servers.append(dns_policy.server_options("direct", f"dns-direct-{index}", index + 1,
                                                server, target, ca_store))
    lines = [
        f"setLocal({dns_policy.lua(dns_policy.endpoint(address, port))})",
        "setACL({'0.0.0.0/0'})", "setSecurityPollSuffix('')", "setRingBuffersSize(0)",
        "setUDPTimeout(2)", dns_policy.POOL_RULES,
        *dns_policy.render_pool("direct", servers),
        "addAction(EDNSOptionRule(8), RCodeAction(DNSRCode.REFUSED))",
    ]
    if policy["tailnet"]:
        lines.extend([
            'newServer({address="100.100.100.100:53", name="dns-tailnet", pool="tailnet", healthCheckMode="up"})',
            'addAction(SuffixMatchNodeRule({"ts.net"}), PoolAction("tailnet"))',
        ])
    lines.append('routeReal(AllRule(), "direct")')
    return "\n".join(lines) + "\n"


def resolver_command(policy, directory, address, upstreams):
    account = pwd.getpwnam(policy["user"])
    config = directory / "dnsdist.conf"
    system_ca = "/etc/ssl/certs/ca-certificates.crt"
    ca_store = system_ca if Path(system_ca).is_file() else policy["caStore"]
    config.write_text(resolver_config(policy, address, upstreams, ca_store))
    os.chown(config, 0, account.pw_gid)
    config.chmod(0o640)
    return [policy["setpriv"], f"--reuid={account.pw_uid}", f"--regid={account.pw_gid}",
            "--clear-groups", "--pdeathsig=TERM", "--inh-caps=-all,+net_bind_service",
            "--ambient-caps=-all,+net_bind_service", "--bounding-set=-all,+net_bind_service",
            policy["dnsdist"], "--supervised", "--disable-syslog", "-C", str(config)]


def ready(process, address):
    deadline = time.monotonic() + 10
    while process.poll() is None and time.monotonic() < deadline:
        try:
            with socket.create_connection((address, 53), timeout=0.1):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("DNS resolver did not start")


@contextlib.contextmanager
def temporary_resolver(policy, directory, upstreams):
    # Linux routes the whole 127/8 network locally. Each invocation gets its
    # own DNS address without changing the host network namespace or routes.
    address = f"127.53.{secrets.randbelow(254) + 1}.{secrets.randbelow(254) + 1}"
    with (directory / "resolver.log").open("w+") as log:
        process = subprocess.Popen(resolver_command(policy, directory, address, upstreams),
                                   stdout=log, stderr=log, start_new_session=True)
        try:
            try:
                ready(process, address)
            except RuntimeError:
                log.seek(0)
                raise RuntimeError("DNS resolver did not start: " + log.read()[-4096:]) from None
            yield address
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def manage_dns(policy, action, upstreams):
    state = Path(policy["state"])
    with (state / "dns.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = state / "dns.json"
        if action != "show":
            old = json.loads(path.read_text()) if path.exists() else None
            desired = upstreams if action == "set" else policy["upstreams"]
            with tempfile.TemporaryDirectory(prefix="check-", dir=state) as name:
                directory = Path(name)
                directory.chmod(0o711)
                with temporary_resolver(policy, directory, desired):
                    pass
            if action == "set":
                write_json(path, desired)
            else:
                path.unlink(missing_ok=True)
            try:
                subprocess.run([policy["systemctl"], "restart", "site-network-exclude-dns"], check=True)
                with socket.create_connection((policy["address"], 53), timeout=5):
                    pass
            except (OSError, subprocess.CalledProcessError):
                if old is None:
                    path.unlink(missing_ok=True)
                else:
                    write_json(path, old)
                subprocess.run([policy["systemctl"], "restart", "site-network-exclude-dns"], check=False)
                raise RuntimeError("DNS update failed; restored the previous settings")
        print("DNS source: " + ("current boot" if path.exists() else "system defaults"))
        print("\n".join(settings(policy)))


def mount_file(policy, source, destination):
    subprocess.run([policy["mount"], "--bind", str(source), destination], check=True)
    subprocess.run([policy["mount"], "-o", "remount,bind,ro", destination], check=True)


def command_environment(policy, directory, address, uid):
    os.unshare(os.CLONE_NEWNS)
    subprocess.run([policy["mount"], "--make-rprivate", "/"], check=True)
    resolv = directory / "resolv.conf"
    # Preserve search domains and resolver options used by the login session.
    lines = [line for line in Path("/etc/resolv.conf").read_text().splitlines()
             if line.split()[:1] in (["search"], ["domain"], ["options"])]
    resolv.write_text(f"nameserver {address}\n" + "\n".join(lines) + "\n")
    resolv.chmod(0o644)
    mount_file(policy, resolv, "/etc/resolv.conf")
    nss = directory / "nsswitch.conf"
    nss.write_text("\n".join("hosts: files dns" if line.lstrip().startswith("hosts:") else line
                             for line in Path("/etc/nsswitch.conf").read_text().splitlines()) + "\n")
    nss.chmod(0o644)
    mount_file(policy, nss, "/etc/nsswitch.conf")
    if Path("/run/nscd").exists():
        empty = directory / "nscd"
        empty.mkdir(mode=0o755)
        mount_file(policy, empty, "/run/nscd")
    context = directory / "context.json"
    write_json(context, {"uid": uid, "address": address}, 0o644)
    mount_file(policy, context, policy["state"] + "/context.json")


def wait_command(process):
    # Terminal signals already reach the foreground process group. Keep the
    # supervisor alive to reclaim its resolver and mounts after the child exits.
    previous = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGINT, signal.SIGQUIT)}
    previous.update({sig: signal.signal(sig, lambda received, frame: process.send_signal(received))
                     for sig in (signal.SIGTERM, signal.SIGHUP)})
    try:
        code = process.wait()
        return code if code >= 0 else 128 - code
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def privileged(policy, request_path):
    if os.geteuid() != 0 or not excluded(Path("/proc/self/cgroup").read_text()):
        raise RuntimeError("Mullvad process exclusion is not available")
    with open(request_path) as handle:
        caller_env = os.environ.get("SUDO_UID") or os.environ.get("PKEXEC_UID")
        uid = int(caller_env) if caller_env is not None else os.geteuid()
        if os.fstat(handle.fileno()).st_uid != uid:
            raise RuntimeError("request owner differs from the calling user")
        request = json.load(handle)
    account = pwd.getpwuid(uid)
    if request["action"] != "run":
        manage_dns(policy, request["action"], request["dns"])
        return 0
    with tempfile.TemporaryDirectory(prefix="session-", dir=policy["state"]) as name:
        directory = Path(name)
        directory.chmod(0o711)
        resolver = (temporary_resolver(policy, directory, request["dns"]) if request["dns"]
                    else contextlib.nullcontext(policy["address"]))
        with resolver as address:
            command_environment(policy, directory, address, uid)
            process = subprocess.Popen(request["command"], cwd=request["cwd"], env=request["environment"],
                                       user=uid, group=account.pw_gid,
                                       extra_groups=os.getgrouplist(account.pw_name, account.pw_gid))
            return wait_command(process)


def main():
    policy_path = sys.argv[1]
    policy = json.loads(Path(policy_path).read_text())
    args = sys.argv[2:]
    state = Path(policy["state"])
    if args == ["--serve"]:
        if not excluded(Path("/proc/self/cgroup").read_text()):
            raise RuntimeError("Mullvad process exclusion is not available")
        if not (state / "context.json").exists():
            write_json(state / "context.json", {}, 0o644)
        command = resolver_command(policy, state, policy["address"], settings(policy))
        process = subprocess.Popen(command)
        try:
            ready(process, policy["address"])
            address = os.environ.get("NOTIFY_SOCKET")
            if address:
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
                    channel.connect("\0" + address[1:] if address.startswith("@") else address)
                    channel.sendall(b"READY=1")
            return wait_command(process)
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
    if args[:1] == ["--privileged"]:
        return privileged(policy, args[1])
    parser = argparse.ArgumentParser(prog="net direct", description=__doc__,
                                     epilog="Shared DNS: net direct dns {show,reset,set SERVER...}")
    if args[:1] == ["dns"]:
        parser.prog = "net direct dns"
        parser.add_argument("action", nargs="?", default="show", choices=["show", "reset", "set"])
        parser.add_argument("servers", nargs="*")
        parsed = parser.parse_args(args[1:])
        if (parsed.action == "set") != bool(parsed.servers):
            parser.error("dns set requires one or more servers; show/reset take no servers")
        request = {"action": parsed.action, "dns": parsed.servers}
    else:
        parser.add_argument("--dns", action="append", help="DNS upstream for this invocation; may be repeated")
        parser.add_argument("command", nargs=argparse.REMAINDER)
        parsed = parser.parse_args(args)
        command = parsed.command
        if command[:1] == ["--"]:
            command = command[1:]
        command = command or [os.environ.get("SHELL") or pwd.getpwuid(os.getuid()).pw_shell, "-i"]
        context = json.loads((state / "context.json").read_text()) if (state / "context.json").exists() else {}
        if not parsed.dns and context.get("uid") == os.getuid() and excluded(Path("/proc/self/cgroup").read_text()):
            os.execvpe(command[0], command, os.environ)
        request = {"action": "run", "dns": parsed.dns, "command": command,
                   "cwd": os.getcwd(), "environment": dict(os.environ)}
    for server in request["dns"] or []:
        try:
            parse_server(server, policy["knownUpstreams"])
        except ValueError as error:
            parser.error(str(error))
    # sudo/pkexec transports only the request filename. User environment is restored
    # after dropping privileges, including PATH and SSH_AUTH_SOCK.
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") if os.geteuid() != 0 else None
    with tempfile.NamedTemporaryFile(mode="w", prefix="net-direct-", suffix=".json",
                                     dir=runtime_dir) as handle:
        json.dump(request, handle)
        handle.flush()
        command = [policy["exclude"], policy["python"], "-Es", __file__, policy_path,
                   "--privileged", handle.name]
        child_env = None
        if os.geteuid() == 0:
            child_env = {k: v for k, v in os.environ.items() if k not in {"SUDO_UID", "SUDO_GID", "PKEXEC_UID"}}
        elif sys.stdin.isatty():
            command = [policy["sudo"], "--", *command]
        elif subprocess.run([policy["sudo"], "-n", "true"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            command = [policy["sudo"], "-n", "--", *command]
        elif (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")) and Path(
            policy.get("pkexec", "/run/wrappers/bin/pkexec")
        ).is_file():
            command = [policy.get("pkexec", "/run/wrappers/bin/pkexec"), *command]
        else:
            message = "Authentication requires a terminal (sudo) or an active desktop Polkit agent."
            notify_send = policy.get("notifySend")
            if notify_send and (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
                subprocess.run([notify_send, "-u", "critical", "net direct", message], check=False)
            raise RuntimeError(message)
        return wait_command(subprocess.Popen(command, env=child_env))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"net direct: {error}", file=sys.stderr)
        sys.exit(1)
