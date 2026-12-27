"""Run the compiled dnsdist policy on reserved loopback sockets."""
import base64
import contextlib
import json
import secrets
import subprocess
import sys
import time
from types import SimpleNamespace

import dns.edns
import dns.exception
import dns.message
import dns.query

from tests.support import load_script

runtime = load_script("network/runtime_policy.py")


@contextlib.contextmanager
def processes(args, config, root, fragments=None, ipv4_only=False, *, reservations=None, fakeip_exclude=None):
    root.mkdir(parents=True, exist_ok=True)
    source = root / "policy.json"
    source.write_text(json.dumps(config))
    try:
        runtime.prepare(SimpleNamespace(policy=source, fragments=fragments or root / "route.d", dnsdist=args.dnsdist,
                        sing_box=None, provider=None, base=None, connections=None,
                        fakeip_exclude=fakeip_exclude, ipv4_only=ipv4_only), root)
    except subprocess.CalledProcessError as error:
        raise AssertionError((error.stdout + error.stderr).decode(errors="replace")) from error
    with running(args.dnsdist, root, [config[key] for key in ("frontPort", "bootstrapPort", "clientPort")],
                 reservations):
        yield


@contextlib.contextmanager
def running(executable, root, ports, reservations=None):
    path = root / "dnsdist.log"
    with path.open("w") as log:
        if reservations is not None:
            reservations.close()
        process = subprocess.Popen([executable, "--supervised", "--disable-syslog", "-C", str(root / "dnsdist.conf")],
                                   stdout=log, stderr=log, stdin=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 30
            pending = {(port, tcp): "not queried" for port in ports for tcp in (False, True)}
            while pending:
                assert process.poll() is None, f"dnsdist exited with status {process.returncode}"
                for port, tcp in list(pending):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AssertionError(f"DNS stack not ready after 30s: {pending}")
                    try:
                        response = query(port, "ready.example.org", ecs=True, tcp=tcp, timeout=min(1, remaining))
                    except (OSError, EOFError, dns.exception.Timeout) as error:
                        pending[port, tcp] = f"{type(error).__name__}: {error}"
                    else:
                        if response.rcode() == dns.rcode.REFUSED:
                            del pending[port, tcp]
                        else:
                            pending[port, tcp] = response.to_text()
                if pending:
                    time.sleep(min(0.05, max(0, deadline - time.monotonic())))
            yield
            assert process.poll() is None
        except BaseException:
            print(path.name + ":\n" + path.read_text(errors="replace")[-12000:], file=sys.stderr, flush=True)
            raise
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def control(root, ports):
    key = root / "control.key"
    key.write_text(base64.b64encode(secrets.token_bytes(32)).decode() + "\n")
    return {"controlKeyFile": str(key), "controlPort": ports.reserve()}


def console(args, directory, command):
    result = subprocess.run([args.dnsdist, "-C", str(directory / "dnsdist.conf"), "-e", command],
                            capture_output=True, text=True, timeout=5, check=True)
    return result.stdout.strip()


def status(args, directory):
    servers, pools = {}, {}
    for line in console(args, directory, "dumpDnsStatus()").splitlines():
        kind, group, *fields = line.split("|")
        if kind == "SRV":
            name, order, protocol, address, state, queries, drops = fields
            servers[group, int(order)] = (name, protocol, address, state, int(queries), int(drops))
        else:
            assert kind == "POOL", line
            pools[group] = tuple(map(int, fields))
    return servers, pools


def query(port, name, kind="A", tcp=False, ecs=False, address="127.0.0.1", timeout=8):
    message = dns.message.make_query(name, kind)
    if ecs:
        message.use_edns(options=[dns.edns.ECSOption("192.0.2.0", 24)])
    return (dns.query.tcp if tcp else dns.query.udp)(message, address, port=port, timeout=timeout)


def marker(message):
    return message.answer[0][0].to_text() if message.answer else None
