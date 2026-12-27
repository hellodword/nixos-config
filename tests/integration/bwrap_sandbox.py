"""Exercise the generated sandbox entry points with an isolated home and checkout."""

import errno
import fcntl
from itertools import product
import json
import os
from pathlib import Path
import pty
import re
import runpy
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from urllib.parse import unquote, urlsplit


def invoke(command, **kwargs):
    result = subprocess.run(command, stdout=subprocess.PIPE, **kwargs)
    if result.returncode != 0:
        parts = []
        for stream in (result.stdout, result.stderr):
            if not stream:
                continue
            text = stream.decode(errors="replace") if isinstance(stream, bytes) else stream
            if text.strip():
                parts.append(text.strip())
        details = f":\n{'\n'.join(parts)}" if parts else ""
        raise AssertionError(f"command {command!r} exited {result.returncode}{details}")
    return result.stdout


def invoke_pty(command, *, input_text, cwd, env, input_after=None, timeout=20):
    master, slave = pty.openpty()
    pending = input_text.encode()
    ready = input_after is None
    chunks = []
    try:
        termios.tcsetwinsize(slave, (24, 80))
        with subprocess.Popen(
            command,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=cwd,
            env=env,
            start_new_session=True,
            preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
        ) as proc:
            os.close(slave)
            slave = -1
            os.set_blocking(master, False)
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    proc.kill()
                    proc.wait(timeout=5)
                    output = b"".join(chunks).decode(errors="replace")
                    raise AssertionError(f"command {command!r} timed out after {timeout}s:\n{output}")
                write_fds = [master] if pending and ready else []
                readable, writable, _ = select.select([master], write_fds, [], min(remaining, 0.2))
                if writable and pending:
                    try:
                        written = os.write(master, pending)
                        pending = pending[written:]
                    except BlockingIOError:
                        pass
                if readable:
                    try:
                        data = os.read(master, 4096)
                    except OSError as exc:
                        if exc.errno == errno.EIO:
                            break
                        raise
                    if not data:
                        break
                    chunks.append(data)
                    if not ready and input_after in b"".join(chunks):
                        ready = True
                elif not pending and proc.poll() is not None:
                    break
            remaining = max(0.1, deadline - time.monotonic())
            try:
                returncode = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
                output = b"".join(chunks).decode(errors="replace")
                raise AssertionError(f"command {command!r} timed out waiting for exit:\n{output}") from None
    finally:
        if slave >= 0:
            os.close(slave)
        os.close(master)
    output = b"".join(chunks).decode(errors="replace")
    if returncode != 0:
        raise AssertionError(f"command {command!r} exited {returncode}:\n{output}")
    return output


def check_bat_pager(command, *, cwd, env):
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", dir=cwd) as sample:
        sample.writelines(f"kitty pager line {n:03d}\n" for n in range(1, 101))
        sample.flush()
        output = invoke_pty([*command, "--paging=always", "--style=plain", "--color=never", sample.name],
                            input_text="q", input_after=b"kitty pager line 001", cwd=cwd, env=env)
    return ("\x1b[?1049h" in output and "\x1b[?1049l" in output
            and "kitty pager line 001" in output and "kitty pager line 100" not in output
            and "terminal is not fully functional" not in output.lower())


class Arguments:
    """Decode the mount and environment operations before bwrap's command separator."""

    def __init__(self, argv):
        boundary = argv.index("--")
        self.command = argv[boundary + 1:]
        self.options = []
        values = iter(argv[:boundary])
        pairs = {"--bind", "--ro-bind", "--dev-bind", "--symlink", "--setenv", "--ro-bind-data"}
        single = {"--cap-drop", "--tmpfs", "--proc", "--dev", "--dir", "--perms",
                  "--remount-ro", "--chdir", "--info-fd"}
        for flag in values:
            count = 2 if flag in pairs else int(flag in single)
            self.options.append((flag, *(next(values) for _ in range(count))))
        self.env = dict(op[1:] for op in self.options if op[0] == "--setenv")

    def index(self, *option):
        return self.options.index(tuple(map(str, option)))


class Sandbox(unittest.TestCase):
    def setUp(self):
        # Keep work outside the implicit /tmp bind, including in unsandboxed Nix builders.
        work = "/build" if os.access("/build", os.W_OK) else "/var/tmp"
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=work, prefix="sandbox-test-"))).resolve()
        self.home = root / "home"
        self.repo = self.home / "dev/project with spaces"
        self.tmp = self.home / "Downloads/temporary"
        runtime_root = self.enterContext(tempfile.TemporaryDirectory(dir="/tmp", prefix="sandbox-test-"))
        self.runtime = Path(runtime_root).resolve() / "runtime"
        for path in (self.tmp, self.repo / "nested", self.home / ".ssh", self.home / "backups",
                     self.repo / ".secrets", self.repo / "tmp/vps", self.repo / "private", self.runtime / "pulse"):
            path.mkdir(mode=0o700, parents=True)
        invoke(["git", "init", "--quiet", self.repo])
        for path in (self.home / "input", self.home / ".ssh/config", self.repo / "ordinary",
                     self.home / "backups/data", self.repo / ".secrets/data", self.repo / ".secrets/granted",
                     self.repo / "tmp/vps/data",
                     self.repo / "keys.txt", self.repo / "project.key"):
            path.write_text("fixture\n")
        (self.home / ".git-credentials").symlink_to("input")
        (self.home / ".pki").symlink_to("absent-target")
        (self.home / ".gemini").symlink_to("backups")
        self.agent = self.runtime / "agent"
        for path in (self.agent, self.runtime / "pipewire-0"):
            sock = self.enterContext(socket.socket(socket.AF_UNIX))
            sock.bind(str(path))
        self.env = {
            "HOME": str(self.home), "TMPDIR": str(self.tmp), "XDG_RUNTIME_DIR": str(self.runtime),
            "SSH_AUTH_SOCK": str(self.agent), "BW_SESSION": "synthetic-session",
            "TERM": "xterm", "COLORTERM": "truecolor", "NO_COLOR": "",
            "TERMINFO": str(self.home / "host-database"), "TERMINFO_DIRS": str(self.home / "host-search-path"),
            "PATH": os.environ["PATH"],
        }

    def record(self, command, *args, cwd=None):
        with subprocess.Popen([command, *args], cwd=cwd or self.repo, env=self.env, stdout=subprocess.PIPE) as proc:
            data, _ = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0)
        parent, *argv = data.decode().removesuffix("\0").split("\0")
        return proc.pid, int(parent), argv

    def wrapper(self, mode, cwd=None):
        production = Path(config["real"][mode]).read_text()
        self.assertRegex(production, rf'exec /nix/store/\S+-bwrap-exec {re.escape(config["bwrap"])} "')
        pid, parent, argv = self.record(config["recorded"][mode], "-c", "echo two words", "", cwd=cwd)
        self.assertEqual(pid, parent)
        passwd, group = argv[-2:]
        home = str(Path(self.env["HOME"]).resolve())
        self.assertEqual(passwd.split(":")[2:], [str(os.getuid()), str(os.getgid()), "", home, "/bin/sh"])
        self.assertEqual(group.split(":")[2:], [str(os.getgid()), ""])
        args = Arguments(argv[:-2])
        private_pid = not mode.startswith("host-pid")
        init = [config["tini"], "-g", "--"] if private_pid else []
        self.assertEqual(args.command, [*init, f'{config["fixture"]}/bin/sandbox-probe',
                                        "--noprofile", "--norc", "-c", "echo two words", ""])
        self.assertEqual(("--as-pid-1",) in args.options, private_pid)
        tini_package = str(Path(config["tini"]).parents[1])
        self.assertNotIn(str(Path(config["tini"]).parent), args.env["PATH"].split(":"))
        info_fd, = [op[1] for op in args.options if op[0] == "--info-fd"]
        self.assertGreater(int(info_fd), 4)
        self.assertEqual(args.options[-1], ("--remount-ro", "/"))
        for option in (("--unshare-user",), ("--disable-userns",), ("--cap-drop", "ALL"),
                       ("--new-session",), ("--clearenv",), ("--tmpfs", "/"),
                       ("--proc", "/proc"), ("--dev", "/dev"),
                       ("--ro-bind-data", "3", "/etc/passwd"), ("--ro-bind-data", "4", "/etc/group")):
            self.assertIn(option, args.options)
        store_binds = [op for op in args.options if op[0] == "--ro-bind" and Path(op[2]).is_relative_to("/nix/store")]
        if mode == "ro-full":
            self.assertEqual(store_binds, [("--ro-bind", "/nix/store", "/nix/store")])
        else:
            for path in (config["fixture"], config["runtime"], config["storeFile"], config["terminfo"]):
                self.assertIn(("--ro-bind", path, path), store_binds)
            self.assertEqual(("--ro-bind", tini_package, tini_package) in store_binds, private_pid)
            self.assertNotIn(("--ro-bind", "/nix/store", "/nix/store"), store_binds)
        terminfo = {"scoped": self.env["TERMINFO_DIRS"], "host-pid-network": "/tmp/terminfo"}
        for key, value in dict(TERM="xterm", COLORTERM="truecolor", NO_COLOR="", LANG="C.UTF-8",
                               TERMINFO_DIRS=terminfo.get(mode, f'{config["terminfo"]}/share/terminfo'),
                               HOME=home, PWD=str(cwd or self.repo)).items():
            self.assertEqual(args.env[key], value)
        self.assertNotIn("TERMINFO", args.env)
        self.assertEqual(args.env.get("BW_SESSION"), "synthetic-session" if mode == "host-pid-network" else None)
        self.assertEqual(args.env.get("SSH_AUTH_SOCK"), str(self.agent) if mode == "scoped" else None)
        self.assertLess(args.index("--clearenv"), min(i for i, op in enumerate(args.options) if op[0] == "--setenv"))
        return args

    def test_hermetic_and_namespaces(self):
        for mode in ("hermetic", "host-pid", "host-pid-network"):
            with self.subTest(mode=mode):
                args = self.wrapper(mode)
                self.assertEqual(("--die-with-parent",) in args.options, mode != "host-pid-network")
                self.assertEqual(("--unshare-all",) in args.options, mode == "hermetic")
                if mode.startswith("host-pid"):
                    for flag in ("--unshare-ipc", "--unshare-uts", "--unshare-cgroup"):
                        args.index(flag)
                    self.assertNotIn(("--unshare-pid",), args.options)
                self.assertEqual(("--unshare-net",) in args.options, mode == "host-pid")
                self.assertNotIn(("--share-net",), args.options)
                self.assertEqual(args.env["TMPDIR"], "/tmp")
                self.assertEqual("SSL_CERT_FILE" in args.env, mode == "host-pid-network")
                for flag, *values in args.options:
                    if flag in ("--ro-bind", "--bind", "--dev-bind"):
                        self.assertFalse(Path(values[0]).is_relative_to(self.home))
                        self.assertNotIn(values[0], ("/", "/tmp", "/etc", "/run/current-system"))

    def test_qrencode_formats(self):
        for key, flags in (("qrencode", ["-t", "utf8"]), ("qrencodePng", ["-t", "png", "-o", "-"])):
            with self.subTest(wrapper=key):
                _, _, argv = self.record(config[key], "-m", "1")
                args = Arguments(argv[:-2])
                args.index("--unshare-all")
                self.assertNotIn(("--share-net",), args.options)
                for flag, *values in args.options:
                    if flag in ("--bind", "--ro-bind", "--dev-bind"):
                        self.assertTrue(Path(values[0]).is_relative_to("/nix/store"), values[0])
                self.assertEqual(args.command[:3], [config["tini"], "-g", "--"])
                payload = args.command[3:]
                self.assertEqual(Path(payload[0]).name, "qrencode")
                self.assertEqual(payload[-2:], ["-m", "1"])
                options = payload[1:-2]
                self.assertIn(options[2:] if options[:1] == ["-t"] else options, ([], ["-o", "-"]))
                output = invoke(payload, input=b"fixture\n", cwd=self.repo, env=self.env, timeout=10)
                self.assertTrue(output, key)
                png = output.startswith(b"\x89PNG\r\n\x1a\n")
                formatted = (not png and bool(re.search("[▀▄█]", output.decode()))
                             if key == "qrencode" else png)
                checks.expect(options == flags and formatted, "qr", key)

    def test_adb_server_listener(self):
        command = shlex.split(config["adbServerExecStart"])
        self.assertEqual(command, [config["adb"], "-L", "tcp:localhost:5037", "nodaemon", "server"])
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        command[2] = f"tcp:localhost:{port}"
        client = [config["adb"], "-L", f"tcp:127.0.0.1:{port}"]
        key = self.home / ".android/adbkey"
        key.parent.mkdir(mode=0o700)
        env = self.env | {"ADB_VENDOR_KEYS": str(key)}
        invoke([*client, "keygen", key], cwd=self.repo, env=env, timeout=10)
        self.assertGreater(key.stat().st_size, 0)
        self.assertGreater(key.with_suffix(".pub").stat().st_size, 0)
        with subprocess.Popen(command, cwd=self.repo, env=env) as server:
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    self.assertIsNone(server.poll(), "adb exited before its listener was ready")
                    listeners = set()
                    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
                        _, local, _, state, *_ = line.split()
                        address, hex_port = local.split(":")
                        if state == "0A" and int(hex_port, 16) == port:
                            listeners.add(address)
                    if listeners:
                        self.assertEqual(listeners, {"0100007F"})
                        break
                    time.sleep(0.05)
                else:
                    self.fail(f"adb did not listen on port {port} within 10 seconds")
                devices = invoke([*client, "devices"], env=env, cwd=self.repo, text=True, timeout=10)
                checks.expect("List of devices attached" in devices.splitlines(), "adb", "devices")
            finally:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    raise

    def test_adb_wrapper(self):
        wrapper = config["adbWrapper"]
        for args in (["-a"], ["-H", "localhost"], ["-P", "5038"], ["-L", "tcp:localhost:5038"],
                     ["server"], ["nodaemon"], ["fork-server"]):
            with self.subTest(args=args):
                result = subprocess.run([wrapper, *args], cwd=self.repo, env=self.env,
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 2, result.stderr)
                checks.expect("adb-server.service" in result.stderr, "adb", "service diagnostic")

        self.env["ADB_SERVER_SOCKET"] = "tcp:127.0.0.1:5038"
        systemctl = rf'''
function {config["systemctl"]} {{
  [[ -d $HOME/.android && $(stat -c %a "$HOME/.android") == 700 ]] || return 1
  printf '%s\0' "$@"
}}
'''
        socket_spec = "tcp:127.0.0.1:5037"
        state = self.home / ".android"
        start = ["--user", "start", "adb-server.service"]
        for command, service_args in ((["keygen", str(state / "test key")], []), (["start-server"], start),
                                      (["devices"], start)):
            with self.subTest(command=command):
                if state.exists():
                    state.rmdir()
                calls = self.intercept_bwrap(wrapper, *command, setup=systemctl)
                if service_args:
                    self.assertEqual(state.stat().st_mode & 0o777, 0o700)
                if command == ["start-server"]:
                    self.assertIn(calls, ([""], start))
                    checks.expect(calls == start, "adb", "start-server")
                    continue
                boundary = calls.index(config["bwrap"])
                self.assertIn(calls[:boundary], ([], start))
                checks.expect(calls[:boundary] == service_args, "adb", command[0])
                args = Arguments(calls[boundary + 1:])
                self.assertEqual(args.command, [config["tini"], "-g", "--", config["adb"], "-L", socket_spec, *command])
                self.assertEqual(args.env["ADB_SERVER_SOCKET"], socket_spec)

    def intercept_bwrap(self, wrapper, *command, setup=""):
        driver = setup + rf'''
function exec {{
  (( $# )) || return 0
  if [[ ${{2:-}} == {config["bwrap"]} ]]; then
    printf '%s\0' "${{@:2}}"
  else
    local launcher=$1
    shift
    source "$launcher" "$@"
  fi
}}
launcher=$1
shift
source "$launcher" "$@"
'''
        data = invoke(["bash", "-c", driver, "wrapper-test", wrapper, *command], cwd=self.repo, env=self.env, timeout=10)
        return data.decode().removesuffix("\0").split("\0")

    def test_bat_paging(self):
        self.env["TERM"] = "xterm-kitty"
        bwrap, *argv = self.intercept_bwrap(config["bat"])
        self.assertEqual(bwrap, config["bwrap"])
        args = Arguments(argv)
        args.index("--ro-bind", "/nix/store", "/nix/store")
        checks.expect(args.env.get("TERM") == self.env["TERM"], "pager", "TERM")
        self.assertNotIn("TERMINFO", args.env)
        self.assertEqual(args.env["TERMINFO_DIRS"], f'{config["terminfo"]}/share/terminfo')
        self.assertEqual(args.command[:3], [config["tini"], "-g", "--"])
        checks.expect(check_bat_pager(args.command[3:], cwd=self.repo, env=args.env), "pager")

    def assert_directory_mask(self, args, path, parent):
        mask = args.index("--tmpfs", path)
        self.assertLess(parent, mask)
        self.assertLess(mask, args.index("--remount-ro", path))

    def test_host_mounts(self):
        for mode, cwd in (("ro-host", self.home), ("rw-work", self.home / "Downloads"), ("ro-full", self.repo)):
            with self.subTest(mode=mode, cwd=cwd):
                args = self.wrapper(mode, cwd=cwd)
                if mode == "ro-full":
                    self.assert_full_read_only_view(args)
                    continue
                base = args.index("--ro-bind", self.home, self.home)
                work = base
                self.assertNotIn(("--bind", str(self.home), str(self.home)), args.options)
                for path in ("/etc", "/tmp"):
                    args.index("--ro-bind", path, path)
                if mode == "rw-work":
                    for path in ("/tmp", self.home / "Downloads", self.tmp):
                        args.index("--bind", path, path)
                    work = args.index("--bind", self.home / "dev", self.home / "dev")
                    self.assertLess(work, args.index("--ro-bind", self.repo / ".git", self.repo / ".git"))
                else:
                    self.assertFalse(any(op[0] == "--bind" for op in args.options))
                    args.index("--share-net")
                    for path in ("/etc/hosts", "/etc/resolv.conf"):
                        source = [op[1] for op in args.options if op[0] == "--ro-bind" and op[2] == path][-1]
                        if Path(path).exists():
                            self.assertEqual(source, path)
                        else:
                            self.assertEqual(Path(source).read_bytes(), b"")
                    self.assertEqual(args.env["SSL_CERT_FILE"], "/etc/ssl/certs/ca-certificates.crt")
                for path in (self.home / ".ssh", self.home / "backups"):
                    self.assert_directory_mask(args, path, base)
                for path in (self.repo / ".secrets", self.repo / "tmp/vps"):
                    self.assert_directory_mask(args, path, work)
                for path in (self.repo / "keys.txt", self.repo / "project.key", self.home / ".pki", self.home / ".gemini",
                             self.home / ".git-credentials"):
                    self.assertLess(work, args.index("--ro-bind", "/dev/null", path))
                self.assertLess(args.index("--tmpfs", self.home), args.index("--ro-bind", "/dev/null", self.home / ".pki"))
                self.assertLess(args.index("--ro-bind", "/dev/null", self.home / ".pki"), args.index("--remount-ro", self.home))
                self.assertLess(args.index("--remount-ro", self.repo / ".secrets"), args.index("--remount-ro", self.home))
                for path in (self.home / ".gnupg", self.home / ".codex", self.home / ".secrets"):
                    self.assertNotIn(("--tmpfs", str(path)), args.options)
                    self.assertNotIn(("--ro-bind", "/dev/null", str(path)), args.options)

    def assert_full_read_only_view(self, args):
        args.index("--unshare-all")
        self.assertNotIn(("--share-net",), args.options)
        self.assertFalse(any(op[0] in ("--bind", "--dev-bind") for op in args.options))
        self.assertEqual(args.env["TMPDIR"], "/run/bwrap-tmp")
        tmp = args.index("--tmpfs", args.env["TMPDIR"])
        self.assertEqual(args.options[tmp - 1], ("--perms", "0700"))
        for entry in Path("/").iterdir():
            if entry.name in ("proc", "dev", "sys", "run", "bin", "nix"):
                continue
            if entry.is_symlink():
                args.index("--symlink", os.readlink(entry), entry)
            elif entry.exists():
                args.index("--ro-bind", entry, entry)
        selected = ("/nix/store", "/nix/var/nix/profiles", "/run/current-system", "/run/booted-system",
                    "/run/nixos", "/run/site-identity")
        self.assertCountEqual([op for op in args.options if op[0] == "--ro-bind"
                               and Path(op[2]).parts[1] in ("nix", "run")],
                              [("--ro-bind", path, path) for path in selected if Path(path).exists()])
        self.assert_directory_mask(args, self.runtime, args.index("--ro-bind", "/tmp", "/tmp"))
        for path in (self.home / ".ssh/config", self.home / "backups/data", self.home / ".git-credentials",
                     self.repo / ".secrets/data", self.repo / "keys.txt", self.repo / "project.key"):
            mount = next(op for op in reversed(args.options) if op[0] in ("--ro-bind", "--tmpfs", "--symlink")
                         and path.is_relative_to(op[-1]))
            self.assertEqual(mount, ("--ro-bind", mount[-1], mount[-1]), path)

    def test_restricted_working_directories(self):
        (self.home / ".config").mkdir()
        (self.home / ".local").mkdir()
        for cwd in (self.home, self.home / ".config", self.home / ".local", self.home / ".ssh",
                    self.repo / ".secrets", self.repo / "tmp/vps"):
            with self.subTest(cwd=cwd):
                self.env["TMPDIR"] = str(cwd)
                args = self.wrapper("rw-work", cwd=cwd)
                self.assertNotIn(("--bind", str(cwd), str(cwd)), args.options)
                self.assertEqual(args.env["TMPDIR"], "/tmp")
        cwd = self.repo / "nested"
        args = self.wrapper("rw-work", cwd=cwd)
        self.assertNotIn(("--bind", str(cwd), str(cwd)), args.options)
        self.assertLess(args.index("--bind", self.home / "dev", self.home / "dev"),
                        args.index("--tmpfs", self.repo / "tmp/vps"))
        outside = self.home / "backups"
        self.env["TMPDIR"] = str(outside)
        args = self.wrapper("rw-work")
        self.assertNotIn(("--bind", str(outside), str(outside)), args.options)

    def test_external_working_directory_and_runtime_tmpdir(self):
        external = self.runtime.parent / "external-work"
        external.mkdir()
        self.env["TMPDIR"] = str(self.runtime)
        for mode, flag in (("ro-host", "--ro-bind"), ("rw-work", "--bind")):
            with self.subTest(mode=mode):
                args = self.wrapper(mode, cwd=external)
                args.index(flag, external, external)
                self.assert_directory_mask(args, self.runtime, args.index(flag, "/tmp", "/tmp"))
                for bind in ("--ro-bind", "--bind"):
                    self.assertNotIn((bind, str(self.runtime), str(self.runtime)), args.options)

        missing = self.home / "synthetic/home"
        self.env["HOME"] = str(missing)
        args = self.wrapper("ro-full", cwd=external)
        create = args.index("--dir", missing)
        self.assertLess(args.index("--tmpfs", missing.parent), create)
        self.assertLess(create, args.index("--remount-ro", missing.parent))
        self.assertFalse(missing.exists())

    def test_rw_work_preserves_external_tmpdir_above_cwd(self):
        tmp = self.home.parent / "checkout/tmp/.cache/shell/tmp"
        source = tmp / "sub/source"
        source.mkdir(parents=True)
        self.assertFalse(tmp.is_relative_to("/tmp"))
        self.env["TMPDIR"] = str(tmp)
        args = self.wrapper("rw-work", cwd=source)
        self.assertLess(args.index("--bind", tmp, tmp), args.index("--bind", source, source))
        self.assertEqual(args.env["TMPDIR"], str(tmp))

    def ipc_sockets(self):
        x11 = Path("/tmp/.X11-unix")
        try:
            x11.mkdir()
        except FileExistsError:
            pass
        else:
            self.addCleanup(x11.rmdir)
        ice = Path("/tmp/.ICE-unix")
        try:
            ice.mkdir()
        except FileExistsError:
            pass
        else:
            self.addCleanup(ice.rmdir)
        display = Path(self.enterContext(tempfile.TemporaryDirectory(dir=x11))) / "X0"
        agent = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp", prefix="ssh-"))) / "agent"
        tmux_dir = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp", prefix="tmux-")))
        tmux = tmux_dir / "default"
        kitty = Path(f"/tmp/kitty-sandbox-test-{os.getpid()}-{time.monotonic_ns()}")
        for path in (display, agent, tmux, kitty):
            self.enterContext(socket.socket(socket.AF_UNIX)).bind(str(path))
        self.addCleanup(kitty.unlink, missing_ok=True)
        return display, ice, agent, tmux, kitty

    def test_ssh_socket_masks(self):
        display, ice, agent, tmux, kitty = self.ipc_sockets()
        del self.env["XDG_RUNTIME_DIR"]
        self.env["TMPDIR"] = "/tmp"
        for mode, flag in (
            ("ro-host", "--ro-bind"),
            ("rw-work", "--bind"),
            ("scoped", "--bind"),
            ("ro-full", "--ro-bind"),
        ):
            with self.subTest(mode=mode):
                args = self.wrapper(mode)
                base = args.index(flag, "/tmp", "/tmp")
                self.assert_directory_mask(args, agent.parent, base)
                self.assert_directory_mask(args, display.parents[1], base)
                self.assert_directory_mask(args, ice, base)
                self.assert_directory_mask(args, tmux.parent, base)
                self.assertLess(base, args.index("--ro-bind", "/dev/null", kitty))
                self.assertEqual(("--ro-bind", "/dev/null", str(self.agent)) in args.options, mode != "scoped")

    def test_protected_credentials_and_rw_work_git_metadata(self):
        extra_protected = [
            self.home / ".android",
            self.home / ".config/opencode",
            self.home / ".local/share/opencode",
            self.home / ".local/state/opencode",
            self.home / ".config/mozilla/firefox",
            self.home / ".cache/mozilla/firefox",
            self.home / ".config/mozilla/firefox-direct",
            self.home / ".cache/mozilla/firefox-direct",
            self.home / ".config/google-chrome",
            self.home / ".config/google-chrome-direct",
            self.home / ".cache/google-chrome-direct",
        ]
        for path in extra_protected:
            path.mkdir(mode=0o700, parents=True)
            (path / "secret").write_text("fixture\n")

        bare = self.home / "dev/bare.git"
        invoke(["git", "init", "--bare", "--quiet", bare])
        bare_wt = bare / "worktrees/linked"
        bare_wt.mkdir(parents=True)
        (bare_wt / "commondir").write_text("../..\n")
        worktree = self.home / "dev/linked-worktree"
        worktree.mkdir()
        (worktree / ".git").write_text(f"gitdir: {bare_wt}\n")

        symlink_repo = self.home / "dev/symlink-git"
        symlink_repo.mkdir()
        target_dir = self.home / "dev/ordinary-dir"
        target_dir.mkdir()
        (symlink_repo / ".git").symlink_to(target_dir)

        for mode in ("ro-host", "rw-work"):
            with self.subTest(mode=mode):
                args = self.wrapper(mode, cwd=self.repo)
                home_bind = args.index("--ro-bind", self.home, self.home)
                for path in extra_protected:
                    self.assert_directory_mask(args, path, home_bind)
                if mode == "rw-work":
                    dev_bind = args.index("--bind", self.home / "dev", self.home / "dev")
                    for git_path in (self.repo / ".git", worktree / ".git", bare):
                        self.assertLess(dev_bind, args.index("--ro-bind", git_path, git_path))
                    self.assertNotIn(("--ro-bind", str(symlink_repo / ".git"), str(symlink_repo / ".git")), args.options)
                    self.assertNotIn(("--ro-bind", str(target_dir), str(target_dir)), args.options)

        ext_repo = self.home.parent / "external-git-repo"
        ext_hooks = ext_repo / ".git/hooks"
        ext_hooks.mkdir(parents=True)
        args = self.wrapper("rw-work", cwd=ext_hooks)
        args.index("--ro-bind", ext_hooks, ext_hooks)
        self.assertNotIn(("--bind", str(ext_hooks), str(ext_hooks)), args.options)

    def test_audio_inside_masked_runtime(self):
        self.env["TMPDIR"] = "/tmp"
        args = self.wrapper("scoped")
        self.assert_directory_mask(args, self.runtime, args.index("--bind", "/tmp", "/tmp"))
        binds = [op for op in args.options if op[0] in ("--bind", "--ro-bind", "--dev-bind")
                 and Path(op[2]).is_relative_to(self.runtime)]
        self.assertCountEqual(binds, [("--ro-bind", str(path), str(path))
                                      for path in (self.runtime / "pulse", self.runtime / "pipewire-0")])
        for op in binds:
            self.assertLess(args.index("--tmpfs", self.runtime), args.index(*op))
            self.assertLess(args.index(*op), args.index("--remount-ro", self.runtime))

    def test_nested_masks(self):
        repo = self.home / ".codex"
        (repo / ".secrets").mkdir(parents=True)
        (repo / ".git").write_text(f"gitdir: {self.repo / '.git'}\n")
        key = repo / "link.key"
        key.symlink_to("keys.txt")
        args = self.wrapper("ro-host", cwd=repo)
        self.assert_directory_mask(args, repo, args.index("--ro-bind", self.home, self.home))
        self.assertEqual(args.options.count(("--tmpfs", str(repo))), 1)
        self.assertNotIn(("--tmpfs", str(repo / ".secrets")), args.options)
        self.assertNotIn(("--remount-ro", str(repo / ".secrets")), args.options)
        self.assertNotIn(("--ro-bind", "/dev/null", str(key)), args.options)

    def test_repository_symlink_mountpoint(self):
        key = self.repo / "link.key"
        key.symlink_to("ordinary")
        args = self.wrapper("ro-host")
        self.assert_directory_mask(args, self.repo, args.index("--ro-bind", self.home, self.home))
        self.assertLess(args.index("--tmpfs", self.repo), args.index("--ro-bind", "/dev/null", key))
        args = self.wrapper("rw-work")
        self.assertLess(args.index("--bind", self.home / "dev", self.home / "dev"),
                        args.index("--ro-bind", "/dev/null", key))
        self.assertNotIn(("--tmpfs", str(self.repo)), args.options)

    def test_mask_inside_a_scoped_grant(self):
        outer = self.home / ".codex"
        checkout = outer / "checkout"
        inner = checkout / ".secrets"
        inner.mkdir(parents=True)
        (checkout / ".git").mkdir()
        granted = inner / "granted"
        granted.symlink_to(self.home / "input")
        args = self.wrapper("scoped-nested-grants", cwd=checkout)
        home_bind = args.index("--bind", self.home, self.home)
        for path in (outer, self.repo / ".secrets", self.repo / "tmp/vps"):
            self.assert_directory_mask(args, path, home_bind)
        for path in (self.repo / "keys.txt", self.repo / "project.key"):
            self.assertLess(home_bind, args.index("--ro-bind", "/dev/null", path))
        mount = args.index("--ro-bind", checkout, checkout)
        self.assertLess(args.index("--tmpfs", outer), mount)
        self.assert_directory_mask(args, inner, mount)
        self.assertEqual(args.options.count(("--tmpfs", str(inner))), 1)
        self.assertLess(args.index("--tmpfs", inner), args.index("--ro-bind", granted, granted))
        self.assertLess(args.index("--remount-ro", inner), args.index("--remount-ro", outer))

    def test_scoped(self):
        (self.home / ".gnupg").mkdir()
        self.env["XDG_RUNTIME_DIR"] = f"{self.runtime}//./"
        args = self.wrapper("scoped")
        work = args.index("--ro-bind", self.repo, self.repo)
        self.assert_directory_mask(args, self.repo / ".secrets", work)
        for path in (self.home / "input", self.home / ".ssh/config", self.runtime / "pulse",
                     self.runtime / "pipewire-0", self.repo):
            args.index("--ro-bind", path, path)
        state = self.home / "state with spaces"
        self.assertEqual(state.stat().st_mode & 0o777, 0o700)
        args.index("--bind", state, state)
        args.index("--bind", self.tmp, self.tmp)
        for path, flag in (("/dev/bus/usb", "--dev-bind"), ("/sys/bus/usb", "--ro-bind"), ("/sys/devices", "--ro-bind")):
            self.assertEqual((flag, path, path) in args.options, Path(path).is_dir())
        for path in (self.home, self.home / ".ssh", self.home / "absent", Path("/tmp")):
            self.assertNotIn(("--ro-bind", str(path), str(path)), args.options)
        args.index("--ro-bind", self.home / ".gnupg", self.home / ".gnupg")
        self.assertNotIn(("--tmpfs", str(self.home / ".gnupg")), args.options)
        granted = str(self.repo / ".secrets/granted")
        self.assertIn(("--ro-bind", granted, granted), args.options[args.index("--tmpfs", self.repo / ".secrets") + 1:])
        self.assertEqual(args.env["TMPDIR"], str(self.tmp))
        self.assertEqual(args.env["XDG_RUNTIME_DIR"], str(self.runtime))
        self.assertEqual(args.env["FIXED_VALUE"], "declared $value")

    def test_restricted_scoped_working_roots(self):
        for path in (self.runtime, Path("/etc"), Path("/persist")):
            with self.subTest(path=path):
                self.env["TMPDIR"] = str(path)
                args = self.wrapper("scoped", cwd=path if path.is_dir() else self.repo)
                for flag in ("--ro-bind", "--bind"):
                    self.assertNotIn((flag, str(path), str(path)), args.options)
                self.assertEqual(args.env["TMPDIR"], "/tmp")

    def test_scoped_read_only_tmpdir(self):
        self.env["TMPDIR"] = str(self.repo / "nested")
        args = self.wrapper("scoped-ro-cwd")
        args.index("--ro-bind", self.repo, self.repo)
        args.index("--tmpfs", "/tmp")
        self.assertEqual(args.env["TMPDIR"], "/tmp")

    def test_scoped_writable_cwd_under_home(self):
        for path in (self.home, self.home.parent, self.home / "backups", self.home / ".local"):
            with self.subTest(path=path):
                path.mkdir(exist_ok=True)
                self.env["TMPDIR"] = str(path)
                args = self.wrapper("scoped-rw-cwd", cwd=path)
                for flag in ("--bind", "--ro-bind"):
                    self.assertNotIn((flag, str(path), str(path)), args.options)
                args.index("--dir", path)
                args.index("--chdir", path)
                self.assertEqual(args.env["TMPDIR"], "/tmp")
        self.env["TMPDIR"] = str(self.tmp)
        args = self.wrapper("scoped-rw-cwd")
        for path in (self.repo, self.tmp):
            args.index("--bind", path, path)
        tmp = self.home / "state with spaces/tmp"
        tmp.mkdir(parents=True)
        self.env["TMPDIR"] = str(tmp)
        args = self.wrapper("scoped")
        args.index("--bind", tmp, tmp)
        self.assertEqual(args.env["TMPDIR"], str(tmp))

    def test_scoped_working_paths_preserve_secrets(self):
        vps = self.repo / "tmp/vps"
        child = vps / "subdir"
        child.mkdir()
        for mode, bind in (("scoped-ro-cwd", "--ro-bind"), ("scoped-rw-cwd", "--bind")):
            for path in (self.home / ".ssh", self.repo / ".secrets"):
                with self.subTest(mode=mode, cwd=path):
                    self.env["TMPDIR"] = str(child)
                    args = self.wrapper(mode, cwd=path)
                    for restricted in (path, child):
                        for flag in ("--bind", "--ro-bind"):
                            self.assertNotIn((flag, str(restricted), str(restricted)), args.options)
                    self.assertEqual(args.env["TMPDIR"], "/tmp")
            with self.subTest(mode=mode, tmpdir=vps):
                self.env["TMPDIR"] = str(vps)
                args = self.wrapper(mode)
                self.assert_directory_mask(args, vps, args.index(bind, self.repo, self.repo))
                for flag in ("--ro-bind", "--bind"):
                    self.assertNotIn((flag, str(vps), str(vps)), args.options)
                self.assertEqual(args.env["TMPDIR"], "/tmp")

        alias = self.home / ".ssh/checkout"
        alias.symlink_to(self.repo, target_is_directory=True)
        self.env["PWD"] = str(alias)
        args = self.wrapper("scoped-rw-cwd", cwd=self.repo)
        self.assertNotIn(("--bind", str(self.repo), str(self.repo)), args.options)

    def test_invalid_audio_runtime(self):
        for runtime in (os.path.relpath(self.runtime, self.repo), f"{self.runtime}/../runtime"):
            with self.subTest(runtime=runtime):
                self.env["XDG_RUNTIME_DIR"] = runtime
                args = self.wrapper("scoped")
                self.assertNotIn("XDG_RUNTIME_DIR", args.env)
                self.assertFalse(any(op[0] == "--ro-bind" and Path(op[1]).name in {"pulse", "pipewire-0"}
                                     for op in args.options))

    def test_tool_policies(self):
        wrangler = f'{config["wrangler"]}/bin/wrangler'
        _, _, argv = self.record(wrangler, "--help")
        plain = Arguments(argv)
        plain.index("--dir", self.repo)
        plain.index("--ro-bind", config["terminfo"], config["terminfo"])
        self.assertEqual(plain.env["TERMINFO_DIRS"], f'{config["terminfo"]}/share/terminfo')
        self.assertNotIn("TERMINFO", plain.env)
        self.assertNotIn(("--ro-bind", str(self.repo / "ordinary"), str(self.repo / "ordinary")), plain.options)
        for marker in ("wrangler.json", "wrangler.jsonc", "wrangler.toml"):
            marker = self.repo / marker
            marker.touch()
            _, _, argv = self.record(wrangler, "deploy")
            args = Arguments(argv)
            start = args.index("--tmpfs", self.repo)
            self.assert_directory_mask(args, self.repo, -1)
            self.assertLess(start, args.index("--ro-bind", self.repo / "ordinary", self.repo / "ordinary"))
            args.index("--bind", self.repo / ".wrangler", self.home / ".config/.wrangler")
            self.assertTrue(any(op[0] == "--bind" and op[2] == str(self.repo / ".wrangler") for op in args.options))
            self.assertEqual(args.env["WRANGLER_SEND_METRICS"], "false")
            cache = self.repo / "tmp/.cache/nixos-config-tools/wrangler"
            self.assertEqual(args.env["WRANGLER_CACHE_DIR"], str(cache / "cache"))
            self.assertEqual(args.env["WRANGLER_LOG_PATH"], str(cache / "logs"))
            self.assertEqual(args.env["MINIFLARE_CACHE_DIR"], str(cache / "cache/miniflare"))
            self.assertNotIn("SSH_AUTH_SOCK", args.env)
            marker.unlink()
        tool = f'{config["tool"]}/bin/sandbox-probe'
        (self.repo / "probe.toml").touch()
        _, _, argv = self.record(tool)
        args = Arguments(argv)
        args.index("--ro-bind", self.home / "input", self.home / "input")
        args.index("--bind", self.home / "Downloads", self.home / "Downloads")
        private = self.repo / "private"
        self.assertLess(args.index("--ro-bind", self.repo, self.repo), args.index("--tmpfs", self.repo))
        self.assert_directory_mask(args, private, args.index("--tmpfs", self.repo))
        self.assertLess(args.index("--remount-ro", private), args.index("--remount-ro", self.repo))
        args.index("--ro-bind", self.agent, self.agent)
        self.assertEqual(args.env["SSH_AUTH_SOCK"], str(self.agent))
        self.assertEqual(args.env["TERMINFO_DIRS"], self.env["TERMINFO_DIRS"])
        _, _, argv = self.record(config["toolWithTerminfo"])
        declared = Arguments(argv)
        self.assertEqual(declared.env["TERMINFO_DIRS"], str(Path(declared.env["XDG_CACHE_HOME"]) / "terminfo"))

        _, _, argv = self.record(config["recordedDevTools"]["actionlint"])
        actionlint = Arguments(argv)
        self.assertNotIn(("--share-net",), actionlint.options)
        self.assertIsNotNone(shutil.which("shellcheck", path=actionlint.env["PATH"]))

        _, _, argv = self.record(config["recordedDevTools"]["singBox"], "check")
        sing_box = Arguments(argv)
        sing_box.index("--share-net")
        self.assertLess(
            sing_box.index("--tmpfs", self.repo / "tmp"),
            sing_box.index("--bind", self.repo / "tmp/devtools/network", self.repo / "tmp/devtools/network"),
        )

        _, _, argv = self.record(config["recordedDevTools"]["oranc"], "--help")
        oranc = Arguments(argv)
        oranc.index("--share-net")
        oranc.index("--ro-bind", "/nix/store", "/nix/store")
        oranc.index("--bind", self.repo / "tmp/devtools/cache", self.repo / "tmp/devtools/cache")

        _, _, argv = self.record(config["recordedDevTools"]["nixfmt"], "--check", "ordinary")
        nixfmt = Arguments(argv[:-2])
        self.assertNotIn(("--share-net",), nixfmt.options)
        nixfmt.index("--bind", self.home / "dev", self.home / "dev")

        for parent, cwd in ((private, private / "sub"), (self.repo / "tmp", self.repo / "tmp/vps/subscriptions/sub")):
            with self.subTest(cwd=cwd):
                cwd.mkdir(parents=True)
                (cwd / "probe.toml").touch()
                _, _, argv = self.record(tool, cwd=cwd)
                args = Arguments(argv)
                empty = args.index("--dir", cwd)
                self.assertLess(args.index("--tmpfs", parent), empty)
                self.assertLess(empty, args.index("--remount-ro", parent))
                self.assertLess(args.index("--remount-ro", private), args.index("--remount-ro", self.repo / "tmp"))
                self.assertNotIn(("--tmpfs", str(cwd)), args.options)

    def test_colmena_ssh_and_deployment_files(self):
        vps = self.repo / "tmp/vps"
        for name in ("secrets", "subscriptions"):
            (vps / name).mkdir()
        self.env.update(NIX_CONFIG="warn-dirty = false", SSH_CONFIG_FILE=str(self.home / ".ssh/config"))
        _, _, argv = self.record(config["colmena"], "eval")
        args = Arguments(argv)
        args.index("--share-net")
        args.index("--ro-bind", "/nix/store", "/nix/store")
        grant = args.index("--ro-bind", vps, vps)
        self.assertLess(args.index("--tmpfs", self.repo / "tmp"), grant)
        for name in ("secrets", "subscriptions"):
            self.assert_directory_mask(args, vps / name, grant)
        args.index("--ro-bind", self.home / ".ssh", self.home / ".ssh")
        args.index("--ro-bind", self.agent, self.agent)
        for name in ("SSH_AUTH_SOCK", "SSH_CONFIG_FILE", "NIX_CONFIG"):
            self.assertEqual(args.env[name], self.env[name])
        self.assertEqual(shutil.which("nc", path=args.env["PATH"]), config["netcat"])
        # A Nix builder may lack both host directories. Check the installed policy too.
        launcher = shlex.split(Path(config["colmena"]).read_text(), comments=True)
        policy_file, = (Path(arg) for arg in launcher if arg.endswith("-sandbox.json"))
        policy = json.loads(policy_file.read_text())
        for path in ("/etc/ssh", "/run/site-identity"):
            self.assertIn(path, policy["roPaths"])
            if Path(path).exists():
                args.index("--ro-bind", path, path)

    def test_restic_keeps_host_pid_for_lock_recovery(self):
        self.env["RESTIC_REPOSITORY"] = "rest:http://localhost/fixture"
        _, _, argv = self.record(config["restic"], "snapshots")
        args = Arguments(argv[:-2])
        self.assertEqual(Path(args.command[0]).name, "restic")
        self.assertEqual(args.command[1:], ["snapshots"])
        self.assertEqual(args.env["RESTIC_REPOSITORY"], self.env["RESTIC_REPOSITORY"])
        args.index("--unshare-user")
        args.index("--proc", "/proc")
        for flag in ("--unshare-all", "--unshare-pid", "--unshare-net"):
            self.assertNotIn((flag,), args.options)

    def test_restic_cache(self):
        shell_cache = Path("tmp/.cache/nixos-config-tools/shell/cache")
        external = self.home.parent / "external checkout"
        external.mkdir()
        invoke(["git", "init", "--quiet", external])
        source = external / "tmp/source"
        source.mkdir(parents=True)
        protected = external / "tmp/vps/cache"
        readonly = self.home / ".cache"
        for root in (external / shell_cache, self.repo / shell_cache, protected, readonly):
            root.mkdir(parents=True)

        for root in (None, readonly, protected, external / "missing", external / shell_cache, self.repo / shell_cache):
            with self.subTest(root=root):
                if root is not None:
                    self.env["XDG_CACHE_HOME"] = str(root)
                _, _, argv = self.record(config["restic"], "snapshots", cwd=source)
                args = Arguments(argv[:-2])
                self.assertNotIn("RESTIC_CACHE_DIR", args.env)
                if root in (external / shell_cache, self.repo / shell_cache):
                    self.assertEqual(args.env["XDG_CACHE_HOME"], str(root))
                    args.index("--bind", root / "restic", root / "restic")
                    self.assertTrue((root / "restic").is_dir())
                else:
                    self.assertEqual(args.env["XDG_CACHE_HOME"], "/run/bwrap-cache")
                    cache_tmp = args.index("--tmpfs", "/run/bwrap-cache")
                    self.assertEqual(args.options[cache_tmp - 1], ("--perms", "0700"))
                    if root is not None:
                        self.assertFalse((root / "restic").exists())
        self.env["RESTIC_CACHE_DIR"] = str(self.tmp)
        _, _, argv = self.record(config["restic"], "restore", cwd=source)
        self.assertEqual(Arguments(argv[:-2]).env["RESTIC_CACHE_DIR"], str(self.tmp))

    def bash_prompts(self, *commands, **env):
        # Start here so the terminal never echoes the directory as command input.
        literal = r"项目 $dollar\backslash\$dollar `true` $(>RAN)"
        cwd = self.home / (literal + " ctl\x01\x02\n\x1b[2J")
        cwd.mkdir()
        rc = self.home / "prompt.bash"
        rc.write_text(rf'''
PROMPT_COMMAND=('printf "%s\n" "$?" >> "$HOME/status"')
# After unset, EPOCHREALTIME is a regular variable that commands can advance.
unset EPOCHREALTIME
EPOCHREALTIME=100.900000
tailscale() {{ :; }}
bash_init={shlex.quote(config["bashInit"])}
source "$bash_init"
shopt -q promptvars || exit 1
''')
        zoxide = self.home / "zoxide"
        zoxide.write_text(f'#!{shutil.which("bash")}\nprintf "%s\\n" "$@" "$BW_SESSION" >> "$HOME/visits"\n')
        zoxide.chmod(0o700)
        env = self.env | env | {"LANG": "C.UTF-8", "dollar": "EXPANDED", "PATH": f'{self.home}:{self.env["PATH"]}'}
        lines = (*commands, "exit 0")
        output = invoke_pty(["bash", "--noprofile", "--rcfile", str(rc), "-i"],
                            input_text="\n".join(lines) + "\n", cwd=cwd, env=env)
        visits = (self.home / "visits").read_text()
        self.assertIn(str(cwd), visits)
        self.assertNotIn(env["BW_SESSION"], output + visits)
        self.assertNotRegex(output, r"\b(?:fatal|error):")
        self.assertNotIn("\x1b[2J", output)
        reports = re.findall(r"\x1b\]7;(file://[^\a\x1b]+)", output)
        checks.expect(str(cwd) in [unquote(urlsplit(uri).path) for uri in reports], "marks", "working directory")
        plain = re.sub(r"\x1b\[[\d;]*m", "", output)
        prompts = re.findall(r"133;A(?:\a|\x1b\\)(.*?)❯", plain, re.S)
        if not checks.expect(len(prompts) == len(lines), "marks", "prompt boundaries"):
            prompts = []
        visible = prompts[0] if prompts else re.sub(r"\x1b\].*?(?:\a|\x1b\\)", "", plain, flags=re.S)
        self.assertIn(f"~/{literal}", visible)
        self.assertRegex(visible, r"ctl[^\x01\x02\r\n\x1b]+\[2J")
        self.assertFalse(any(self.home.rglob("RAN")))
        statuses = (self.home / "status").read_text().split()
        command_mark = "133;C;cmdline=" if "KITTY_INSTALLATION_DIR" in env else "133;C"
        checks.expect(output.count(command_mark) == sum(bool(line) for line in lines)
                      and re.findall(r"133;D;(\d+)", output) == statuses, "marks", "command lifecycle")
        return statuses, prompts

    def test_bash_prompt_command_status_and_duration(self):
        statuses, prompts = self.bash_prompts(
            'source "$bash_init" && false | true',
            "set -o pipefail; false | true",
            "EPOCHREALTIME=104.050000; (exit 7)",
            "",
            "EPOCHREALTIME=100.000000",
            KITTY_INSTALLATION_DIR=config["kittyDir"], TERM="xterm-kitty",
        )
        self.assertEqual(statuses, ["0", "0", "1", "7", "7", "0"])
        if prompts:
            initial, pipeline, failed, slow, empty, recovered = prompts
            checks.expect("exit " not in initial + pipeline + recovered and "exit 1" in failed
                          and "exit 7" in slow and "took 3s" in slow
                          and "took " not in initial + pipeline + failed + empty + recovered, "prompt")

    def test_bash_prompt_directory_and_git_session(self):
        branch = "topic/$(>RAN)"
        git = ["git", "-C", self.repo]
        invoke([*git, "symbolic-ref", "HEAD", f"refs/heads/{branch}"], env=self.env)
        invoke([*git, "remote", "add", "laptop-git-backup", self.home], env=self.env)
        invoke([*git, "remote", "set-url", "--push", "laptop-git-backup", self.home / "backups/target"], env=self.env)

        trace = self.home / "git-trace"
        statuses, prompts = self.bash_prompts(
            f'source "$bash_init" && cd {shlex.quote(str(self.repo / "nested"))}',
            'test -s "$GIT_TRACE2_EVENT" && mkdir "$HOME/backups/target"',
            "BW_SESSION=; git -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm first --allow-empty"
            " && git switch -q --detach",
            'rmdir "$HOME/backups/target"',
            "cd ~",
            VTE_VERSION="8401", GIT_TRACE2_EVENT=str(trace), GIT_TRACE2_ENV_VARS="BW_SESSION",
        )
        self.assertEqual(statuses, ["0"] * 6)
        self.assertNotIn(self.env["BW_SESSION"], trace.read_text())
        revision = invoke([*git, "rev-parse", "--short", "HEAD"], env=self.env, text=True).strip()
        if prompts:
            special, worktree, available, detached, missing, home = prompts
            checks.expect("~/dev/project with spaces/nested" in worktree and f" {branch}" in worktree
                          and revision in detached and branch not in detached, "git", "branch")
            checks.expect("[NO BACKUP]" in worktree and "[NO BACKUP]" in missing
                          and "[NO BACKUP]" not in special + available + detached + home, "git", "backup")
            checks.expect("[BW]" in available and "[BW]" not in detached + missing + home, "git", "session")

    def test_static_etc_dependencies(self):
        static_etc_mounts = runpy.run_path(config["sandboxSource"])["static_etc_mounts"]
        etc = self.runtime.parent / "etc"
        ssh, static = etc / "ssh", etc / "static"
        store = self.runtime.parent / "nix/store"
        tree, package, config_files = store / "system-etc/etc", store / "package", store / "config-files"
        for path in (ssh, tree / "ssh", package / "defaults", config_files):
            path.mkdir(parents=True)
        static.symlink_to(tree)
        (config_files / "client.conf").touch()
        (package / "defaults/client.conf").symlink_to(config_files / "client.conf")
        (tree / "ssh/client.d").symlink_to(package / "defaults")
        (ssh / "client.d").symlink_to("../static/ssh/client.d")
        unrelated = store / "unrelated"
        unrelated.touch()
        (ssh / "other").symlink_to(unrelated)
        (ssh / "dangling").symlink_to(static / "absent")
        self.assertEqual(static_etc_mounts(ssh, static, store), {static, package, config_files})
        (ssh / "client.d").unlink()
        self.assertEqual(static_etc_mounts(ssh, static, store), set())

    def test_production_desktop_packages(self):
        root = Path(config["userPackages"])
        recorded_root = Path(config["recordedDesktopPackages"])
        self.assertEqual(config["mimeDefaults"]["image/png"], ["imv.desktop"])
        self.assertEqual(config["mimeDefaults"]["image/jpeg"], ["imv.desktop"])
        self.assertNotIn("feh", config["bashAliases"])
        self.assertFalse((root / "bin/feh").exists())
        self.assertIn('user_pref("network.trr.mode", 5);', config["firefoxDirectUserJs"])
        self.assertIn("Hidden=true", config["kdeconnectAutostartMask"].splitlines())

        kdeconnect = ("kdeconnectd", "kdeconnect-app", "kdeconnect-cli", "kdeconnect-indicator")
        remmina = ("remmina", "remmina-file-wrapper")
        free_bwrap_bins = (
            "firefox",
            "imv",
            "imv-wayland",
            "imv-dir",
            "libreoffice",
            "soffice",
            "bitwarden",
            "bw",
            "mpv",
            "sqlitebrowser",
            *remmina,
            *kdeconnect,
        )
        executables = {}
        for wrapped in free_bwrap_bins:
            binary = (root / "bin" / wrapped).resolve(strict=True)
            executables[wrapped] = binary
            text = binary.read_text()
            self.assertNotIn("firejail", text.lower(), wrapped)
            self.assertIn("-bwrap-exec", text, wrapped)
            self.assertIn(config["bwrap"], text, wrapped)

        for script_name in ("firefox-origin", "firefox-direct"):
            script = (root / "bin" / script_name).resolve(strict=True).read_text()
            self.assertNotIn("firejail", script.lower(), script_name)

        self.assertIn(f'{executables["firefox"]} --no-remote -P origin', (root / "bin/firefox-origin").read_text())
        self.assertNotIn("wayland-secctx-launch", executables["kdeconnect-cli"].read_text())
        self.assertNotIn("wayland-secctx-launch", executables["bw"].read_text())
        self.assertNotIn("bwrap-dbus-launch", executables["bw"].read_text())
        self.assertIn("--secret-env BW_SESSION", executables["bw"].read_text())

        self.assertEqual(
            [Path(shlex.split(cmd)[0]).resolve(strict=True) for cmd in config["kdeconnectExecStart"]],
            [executables["kdeconnectd"]],
        )
        self.assertEqual(
            [Path(shlex.split(cmd)[0]).resolve(strict=True) for cmd in config["kdeconnectIndicatorExecStart"]],
            [executables["kdeconnect-indicator"]],
        )
        for entry, *entry_binaries in (
            ("share/applications/firefox.desktop", "firefox"),
            ("share/applications/imv.desktop", "imv"),
            ("share/applications/imv-dir.desktop", "imv-dir"),
            ("share/applications/mpv.desktop", "mpv"),
            ("share/applications/sqlitebrowser.desktop", "sqlitebrowser"),
            ("share/applications/bitwarden.desktop", "bitwarden"),
            ("etc/xdg/autostart/org.kde.kdeconnect.daemon.desktop", "kdeconnectd"),
            ("share/dbus-1/services/org.kde.kdeconnect.service", "kdeconnectd"),
            ("share/applications/org.kde.kdeconnect.app.desktop", "kdeconnect-app"),
            ("share/applications/org.kde.kdeconnect.nonplasma.desktop", "kdeconnect-indicator"),
            ("share/applications/startcenter.desktop", "libreoffice"),
            ("share/applications/writer.desktop", "libreoffice"),
            ("share/applications/org.remmina.Remmina.desktop", *remmina),
            ("share/applications/org.remmina.Remmina-file.desktop", *remmina),
        ):
            descriptor = root / entry
            self.assertTrue(descriptor.is_file(), descriptor)
            exec_lines = [
                line.removeprefix("Exec=")
                for line in descriptor.read_text().splitlines()
                if line.startswith("Exec=")
            ]
            self.assertTrue(exec_lines, f"Missing Exec= in {entry}")
            targets = {Path(shlex.split(line)[0]).resolve(strict=True) for line in exec_lines}
            self.assertEqual(targets, {executables[name] for name in entry_binaries}, (entry, exec_lines))

        for entry, expected_bin in (
            ("share/applications/google-chrome.desktop", "google-chrome-stable"),
            ("share/applications/anytype.desktop", "anytype"),
        ):
            descriptor = recorded_root / entry
            self.assertTrue(descriptor.is_file(), descriptor)
            exec_lines = [
                line.removeprefix("Exec=")
                for line in descriptor.read_text().splitlines()
                if line.startswith("Exec=")
            ]
            self.assertEqual(
                {Path(shlex.split(line)[0]).resolve(strict=True) for line in exec_lines},
                {(recorded_root / "bin" / expected_bin).resolve(strict=True)},
            )

        # Record bwrap arguments across all production desktop & CLI wrappers.
        def record_args(wrapper_path, *extra_args, cwd=None, extra_env=None):
            run_env = self.env if extra_env is None else (self.env | extra_env)
            with subprocess.Popen(
                [str(wrapper_path), *extra_args],
                cwd=cwd or self.repo,
                env=run_env,
                stdout=subprocess.PIPE,
            ) as proc:
                data, _ = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0, wrapper_path)
            _parent, *argv = data.decode().removesuffix("\0").split("\0")
            return Arguments(argv[:-2])

        nested_userns_allowed = {"firefox", "google-chrome", "google-chrome-stable", "bitwarden", "anytype"}
        for name in (*free_bwrap_bins, "google-chrome", "google-chrome-stable", "anytype"):
            bin_path = (recorded_root / "bin" / name).resolve(strict=True)
            args = record_args(bin_path)
            has_disable_userns = ("--disable-userns",) in args.options
            self.assertEqual(has_disable_userns, name not in nested_userns_allowed, name)

        # Verify TZ forwarding in wrapDesktop and normal vs -direct browser profile/cache isolation.
        ff_args = record_args(recorded_root / "bin/firefox", extra_env={"TZ": "Europe/London"})
        self.assertEqual(ff_args.env.get("TZ"), "Europe/London")
        ff_args.index("--bind", self.home / ".config/mozilla/firefox", self.home / ".config/mozilla/firefox")
        ff_args.index("--bind", self.home / ".cache/mozilla/firefox", self.home / ".cache/mozilla/firefox")
        for forbidden in (".config/mozilla/firefox-direct", ".cache/mozilla/firefox-direct"):
            self.assertNotIn(("--bind", str(self.home / forbidden), str(self.home / forbidden)), ff_args.options)

        ff_direct_text = (recorded_root / "bin/firefox-direct").read_text()
        self.assertIn('export XDG_CACHE_HOME="$HOME/.cache/mozilla/firefox-direct"', ff_direct_text)
        self.assertIn('--profile "$HOME/.config/mozilla/firefox-direct"', ff_direct_text)
        ff_direct_backend = re.search(r"(/nix/store/[^\s\"']+/bin/firefox)\b", ff_direct_text)
        self.assertIsNotNone(ff_direct_backend, ff_direct_text)
        self.assertNotEqual(
            Path(ff_direct_backend.group(1)).resolve(strict=True),
            (recorded_root / "bin/firefox").resolve(strict=True),
        )
        ff_direct_args = record_args(
            ff_direct_backend.group(1),
            extra_env={"XDG_CACHE_HOME": str(self.home / ".cache/mozilla/firefox-direct"), "TZ": "UTC"},
        )
        self.assertNotIn(("--disable-userns",), ff_direct_args.options)
        self.assertEqual(ff_direct_args.env["XDG_CACHE_HOME"], str(self.home / ".cache/mozilla/firefox-direct"))
        self.assertEqual(ff_direct_args.env["TZ"], "UTC")
        ff_direct_args.index(
            "--bind", self.home / ".config/mozilla/firefox-direct", self.home / ".config/mozilla/firefox-direct"
        )
        ff_direct_args.index(
            "--bind", self.home / ".cache/mozilla/firefox-direct", self.home / ".cache/mozilla/firefox-direct"
        )
        for forbidden in (".config/mozilla/firefox", ".cache/mozilla/firefox"):
            self.assertNotIn(
                ("--bind", str(self.home / forbidden), str(self.home / forbidden)), ff_direct_args.options
            )

        chrome_args = record_args(recorded_root / "bin/google-chrome")
        chrome_args.index("--bind", self.home / ".config/google-chrome", self.home / ".config/google-chrome")
        chrome_args.index("--bind", self.home / ".cache/google-chrome", self.home / ".cache/google-chrome")
        for forbidden in (".config/google-chrome-direct", ".cache/google-chrome-direct"):
            self.assertNotIn(("--bind", str(self.home / forbidden), str(self.home / forbidden)), chrome_args.options)

        chrome_direct_text = (recorded_root / "bin/google-chrome-direct").read_text()
        self.assertIn('--user-data-dir="$HOME/.config/google-chrome-direct"', chrome_direct_text)
        self.assertIn('--disk-cache-dir="$HOME/.cache/google-chrome-direct"', chrome_direct_text)
        chrome_direct_backend = re.search(r"(/nix/store/[^\s\"']+/bin/google-chrome)\b", chrome_direct_text)
        self.assertIsNotNone(chrome_direct_backend, chrome_direct_text)
        chrome_direct_args = record_args(chrome_direct_backend.group(1))
        self.assertNotIn(("--disable-userns",), chrome_direct_args.options)
        chrome_direct_args.index(
            "--bind", self.home / ".config/google-chrome-direct", self.home / ".config/google-chrome-direct"
        )
        chrome_direct_args.index(
            "--bind", self.home / ".cache/google-chrome-direct", self.home / ".cache/google-chrome-direct"
        )
        for forbidden in (".config/google-chrome", ".cache/google-chrome"):
            self.assertNotIn(
                ("--bind", str(self.home / forbidden), str(self.home / forbidden)), chrome_direct_args.options
            )

        # Verify Bitwarden Desktop & Anytype run via private xwayland-satellite.
        for xwl_app in ("bitwarden", "anytype"):
            xwl_args = record_args(recorded_root / "bin" / xwl_app)
            self.assertEqual(xwl_args.command[3], config["bwrapXwaylandInit"])
            self.assertIn("--ozone-platform=x11", xwl_args.command)
            self.assertIn("--password-store=gnome-libsecret", xwl_args.command)

        # Verify SQLite Browser mounts safe $PWD read-write for -wal/-shm sidecars while masking repo secrets.
        sqlite_args = record_args(recorded_root / "bin/sqlitebrowser", cwd=self.repo)
        repo_bind = sqlite_args.index("--bind", self.repo, self.repo)
        self.assert_directory_mask(sqlite_args, self.repo / ".secrets", repo_bind)
        self.assertLess(repo_bind, sqlite_args.index("--ro-bind", "/dev/null", self.repo / "keys.txt"))

        # Verify KDE Connect split across daemon, indicator, and CLI.
        kd_args = record_args(recorded_root / "bin/kdeconnectd")
        kd_args.index("--share-net")
        kd_args.index("--ro-bind", self.runtime / "pipewire-0", self.runtime / "pipewire-0")
        self.assertNotIn(("--ro-bind", config["mesa"], config["mesa"]), kd_args.options)

        ki_args = record_args(recorded_root / "bin/kdeconnect-indicator")
        self.assertNotIn(("--share-net",), ki_args.options)
        ki_args.index("--ro-bind", config["mesa"], config["mesa"])

        kc_args = record_args(recorded_root / "bin/kdeconnect-cli")
        self.assertNotIn(("--share-net",), kc_args.options)
        self.assertNotIn(("--ro-bind", config["mesa"], config["mesa"]), kc_args.options)

        # Verify imv roFileArgsUnder single-file read-only mounts under ~/.gemini and ~/.codex/generated_images.
        if (self.home / ".gemini").is_symlink():
            (self.home / ".gemini").unlink()
        gemini_brain = self.home / ".gemini/antigravity-cli/brain/session-1"
        codex_imgs = self.home / ".codex/generated_images"
        gemini_brain.mkdir(mode=0o700, parents=True)
        codex_imgs.mkdir(mode=0o700, parents=True)
        target_shot = gemini_brain / "shot.png"
        dash_shot = gemini_brain / "-dash.png"
        sibling_secret = gemini_brain / "transcript.jsonl"
        escaping_link = gemini_brain / "escape.png"
        codex_shot = codex_imgs / "diagram.png"
        for fpath in (target_shot, dash_shot, sibling_secret, codex_shot):
            fpath.write_text("image-or-secret\n")
        escaping_link.symlink_to(self.home / ".ssh/config")

        imv_abs = record_args(
            recorded_root / "bin/imv",
            "-s",
            "shrink",
            str(target_shot),
            str(codex_shot),
            str(escaping_link),
            str(gemini_brain),
            str(self.home / ".ssh/config"),
        )
        imv_abs.index("--ro-bind", target_shot, target_shot)
        imv_abs.index("--ro-bind", codex_shot, codex_shot)
        for forbidden in (
            self.home / ".gemini",
            gemini_brain,
            sibling_secret,
            escaping_link,
            self.home / ".codex",
            codex_imgs,
            self.home / ".ssh/config",
        ):
            for flag in ("--ro-bind", "--bind"):
                self.assertNotIn((flag, str(forbidden), str(forbidden)), imv_abs.options)

        # Relative arguments from inside ~/.gemini/... do not mount $PWD, only the named target files.
        imv_rel = record_args(
            recorded_root / "bin/imv",
            "shot.png",
            "--",
            "-dash.png",
            cwd=gemini_brain,
        )
        imv_rel.index("--ro-bind", target_shot, target_shot)
        imv_rel.index("--ro-bind", dash_shot, dash_shot)
        for forbidden in (self.home / ".gemini", gemini_brain, sibling_secret):
            for flag in ("--ro-bind", "--bind"):
                self.assertNotIn((flag, str(forbidden), str(forbidden)), imv_rel.options)

        # Validate every production D-Bus filter argument set against live xdg-dbus-proxy.
        dbus_rulesets = set()
        for candidate in (
            *(recorded_root / "bin").iterdir(),
            Path(ff_direct_backend.group(1)),
            Path(chrome_direct_backend.group(1)),
        ):
            resolved = candidate.resolve()
            if not resolved.is_file():
                continue
            text = resolved.read_text(errors="ignore")
            if "--proxy" not in text or config["xdgDbusProxy"] not in text:
                continue
            tokens = shlex.split(text)
            for idx, tok in enumerate(tokens):
                if tok == "--socket" and idx + 2 < len(tokens):
                    sep = tokens.index("--", idx + 2)
                    dbus_rulesets.add(tuple(tokens[idx + 2 : sep]))
        self.assertGreaterEqual(len(dbus_rulesets), 8)

        host_bus = self.runtime / "prod-dbus-check"
        with subprocess.Popen(
            [
                config["dbusDaemon"],
                "--config-file",
                config["sandboxDbusSessionConf"],
                "--address",
                f"unix:path={host_bus}",
                "--nofork",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as daemon:
            try:
                deadline = time.monotonic() + 10
                while not host_bus.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(host_bus.exists())
                for idx, rules in enumerate(sorted(dbus_rulesets)):
                    r_fd, w_fd = os.pipe()
                    proxy_sock = self.runtime / f"prod-proxy-{idx}.sock"
                    with subprocess.Popen(
                        [config["xdgDbusProxy"], f"--fd={w_fd}", f"unix:path={host_bus}", str(proxy_sock), *rules],
                        pass_fds=(w_fd,),
                        stderr=subprocess.PIPE,
                        text=True,
                    ) as proxy_proc:
                        os.close(w_fd)
                        try:
                            ready = os.read(r_fd, 1)
                            time.sleep(0.03)
                            alive = proxy_proc.poll() is None and proxy_sock.is_socket()
                        finally:
                            os.close(r_fd)
                        rc = proxy_proc.wait(timeout=5)
                        err = proxy_proc.stderr.read()
                        self.assertEqual(ready, b"x", (rules, err))
                        self.assertTrue(alive, (rules, rc, err))
                        self.assertEqual(rc, 0, (rules, err))
                        self.assertEqual(err, "", rules)
            finally:
                daemon.terminate()
                daemon.wait(timeout=5)

    def test_bw_unlock_unexported_session_and_wrapper_function(self):
        mock_bin = self.home / "bw-mock-bin"
        mock_bin.mkdir()
        bw_log = self.home / "bw-calls.jsonl"
        for tool_name in ("bw", "zoxide", "tailscale"):
            stub = mock_bin / tool_name
            if tool_name == "bw":
                stub.write_text(
                    f"#!{sys.executable}\n"
                    "import json, os, pathlib, sys\n"
                    f"log = pathlib.Path({str(bw_log)!r})\n"
                    "with log.open('a') as fh:\n"
                    "    fh.write(json.dumps({'argv': sys.argv[1:], 'bw': os.environ.get('BW_SESSION')}) + '\\n')\n"
                    "if sys.argv[1:] == ['unlock', '--raw']:\n"
                    "    print('bw-ephemeral-token-77')\n"
                )
            else:
                stub.write_text("#!/bin/sh\nexit 0\n")
            stub.chmod(0o700)

        rc = self.home / "bw-session.bash"
        rc.write_text(f'source {shlex.quote(config["bashInit"])}\n')
        clean_env = {k: v for k, v in self.env.items() if k != "BW_SESSION"} | {
            "LANG": "C.UTF-8",
            "PATH": f"{mock_bin}:{self.env['PATH']}",
            "VTE_VERSION": "8401",
        }
        child_probe = self.home / "child-env.txt"
        commands = (
            "bw-unlock",
            f'python3 -c "import os, pathlib; pathlib.Path({str(child_probe)!r}).write_text(repr(os.environ.get(\'BW_SESSION\')))"',
            "bw list items",
            "bw-lock",
            "exit 0",
        )
        output = invoke_pty(
            ["bash", "--noprofile", "--rcfile", str(rc), "-i"],
            input_text="\n".join(commands) + "\n",
            cwd=self.home,
            env=clean_env,
        )
        self.assertNotIn("bw-ephemeral-token-77", output)
        self.assertEqual(child_probe.read_text(), "None")
        plain = re.sub(r"\x1b\[[\d;]*m", "", output)
        prompts = re.findall(r"133;A(?:\a|\x1b\\)(.*?)❯", plain, re.S)
        self.assertEqual(len(prompts), len(commands))
        self.assertNotIn("[BW]", prompts[0])
        self.assertIn("[BW]", prompts[1])
        self.assertIn("[BW]", prompts[2])
        self.assertIn("[BW]", prompts[3])
        self.assertNotIn("[BW]", prompts[4])
        calls = [json.loads(line) for line in bw_log.read_text().splitlines()]
        self.assertEqual(
            calls,
            [
                {"argv": ["unlock", "--raw"], "bw": None},
                {"argv": ["list", "items"], "bw": "bw-ephemeral-token-77"},
                {"argv": ["lock"], "bw": "bw-ephemeral-token-77"},
            ],
        )

    def _read_recorded_args(self, path):
        raw = Path(path).read_bytes().decode()
        parent, *argv = raw.removesuffix("\0").split("\0")
        return int(parent), Arguments(argv)

    def test_gpu_devices_and_driver_mounts(self):
        wrapper = config["desktopPrimitives"]["gpu"]
        script_text = Path(wrapper).read_text()
        for snippet in (
            "--dev-bind /dev/dri /dev/dri",
            "/sys/dev/char /sys/devices",
            "/run/opengl-driver /run/opengl-driver-32",
        ):
            self.assertIn(snippet, script_text)

        pid, parent, argv = self.record(wrapper)
        self.assertEqual(pid, parent)
        args = Arguments(argv[:-2])
        args.index("--ro-bind", config["mesa"], config["mesa"])
        for path, flag in (
            ("/dev/dri", "--dev-bind"),
            ("/sys/dev/char", "--ro-bind"),
            ("/sys/devices", "--ro-bind"),
        ):
            self.assertEqual((flag, path, path) in args.options, Path(path).is_dir(), path)
        for path in ("/run/opengl-driver", "/run/opengl-driver-32"):
            self.assertEqual(("--ro-bind", path, path) in args.options, Path(path).exists(), path)

    def test_wayland_security_context_lifecycle_and_fail_closed(self):
        wrapper = config["desktopPrimitives"]["wayland"]
        helper = config["waylandTestHelper"]

        # 1. Headless environment (WAYLAND_DISPLAY unset or socket absent): skips gracefully.
        for headless_env in (
            {k: v for k, v in self.env.items() if k != "WAYLAND_DISPLAY"},
            self.env | {"WAYLAND_DISPLAY": "wayland-nonexistent"},
        ):
            args_file = self.home / "wl-headless-args"
            out = invoke(
                [wrapper, "-c", 'printf "%s" "${WAYLAND_DISPLAY:-unset}"'],
                cwd=self.repo,
                env=headless_env | {"BWRAP_TEST_ARGS_OUT": str(args_file)},
                text=True,
                timeout=10,
            )
            self.assertEqual(out, "unset")
            _, headless_args = self._read_recorded_args(args_file)
            self.assertNotIn("WAYLAND_DISPLAY", headless_args.env)
            self.assertFalse(
                any(op[0] == "--ro-bind" and op[2].endswith("/wayland-0") for op in headless_args.options)
            )
            args_file.unlink()

        # 2. Fail-closed when compositor does not advertise wp_security_context_manager_v1.
        no_secctx_sock = self.runtime / "wayland-nosecctx"
        no_secctx_report = self.home / "wl-nosecctx.json"
        with subprocess.Popen(
            [helper, "--server", "--no-secctx", "--socket", str(no_secctx_sock), "--report", str(no_secctx_report)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as comp_bad:
            try:
                self.assertEqual(comp_bad.stdout.readline().strip(), "READY")
                bad_args_file = self.home / "wl-bad-args"
                failed = subprocess.run(
                    [wrapper, "-c", "exit 0"],
                    cwd=self.repo,
                    env=self.env | {"WAYLAND_DISPLAY": "wayland-nosecctx", "BWRAP_TEST_ARGS_OUT": str(bad_args_file)},
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("wp_security_context_manager_v1", failed.stderr)
                self.assertFalse(bad_args_file.exists())
                self.assertEqual(list(self.runtime.glob("bwrap-runtime.*")), [])
            finally:
                comp_bad.terminate()
                comp_bad.wait(timeout=5)
        self.assertEqual(json.loads(no_secctx_report.read_text()), {"created": False})

        # 3. End-to-end wp_security_context_v1 commit, roundtrip, client connect, and close_fd POLLHUP on exit.
        host_wl = self.runtime / "wayland-host"
        report_file = self.home / "wl-secctx-report.json"
        with subprocess.Popen(
            [
                helper,
                "--server",
                "--exit-on-close",
                "--socket",
                str(host_wl),
                "--report",
                str(report_file),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as comp:
            try:
                self.assertEqual(comp.stdout.readline().strip(), "READY")
                args_file = self.home / "wl-live-args"
                payload = (
                    f'fds=$(ls /proc/self/fd | tr "\\n" ","); '
                    f'probe=$({shlex.quote(helper)} --client-probe); '
                    f'printf "%s\\n%s\\n%s\\n" "$BWRAP_SANDBOX_WAYLAND_DISPLAY" "$fds" "$probe"; '
                    f'read -r _'
                )
                with subprocess.Popen(
                    [wrapper, "-c", payload],
                    cwd=self.repo,
                    env=self.env
                    | {
                        "WAYLAND_DISPLAY": "wayland-host",
                        "BWRAP_TEST_ARGS_OUT": str(args_file),
                        "BWRAP_TEST_USE_BOUND_SOCKETS": "1",
                    },
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ) as sandbox_proc:
                    try:
                        self.assertTrue(select.select([sandbox_proc.stdout], [], [], 10)[0])
                        sandbox_wl_disp = sandbox_proc.stdout.readline().strip()
                        open_fds_line = sandbox_proc.stdout.readline().strip()
                        probe_json = json.loads(sandbox_proc.stdout.readline())

                        self.assertEqual(sandbox_wl_disp, "wayland-0")
                        self.assertTrue(probe_json["saw_shm"])
                        # Nested security-context global must NOT be exposed to the sandboxed client.
                        self.assertFalse(probe_json["saw_secctx"])
                        # close_fd must remain open (no POLLHUP) while the sandbox is still running.
                        self.assertIsNone(comp.poll(), "compositor saw premature close_fd POLLHUP")
                        # Only stdio + opendir fd may exist inside payload (no leaked close_pipe[1]).
                        payload_fds = [int(x) for x in open_fds_line.strip(",").split(",") if x]
                        self.assertLessEqual(len(payload_fds), 4, payload_fds)

                        parent_pid, args = self._read_recorded_args(args_file)
                        self.assertEqual(parent_pid, sandbox_proc.pid)
                        self.assertEqual(args.env["WAYLAND_DISPLAY"], "wayland-0")
                        self.assertEqual(args.env["XDG_RUNTIME_DIR"], str(self.runtime))
                        wl_binds = [
                            op for op in args.options if op[0] == "--ro-bind" and op[2] == str(self.runtime / "wayland-0")
                        ]
                        self.assertEqual(len(wl_binds), 1)
                        self.assertNotEqual(wl_binds[0][1], str(host_wl))
                        self.assertNotIn(("--ro-bind", str(host_wl), str(host_wl)), args.options)
                        self.assertLess(args.index("--tmpfs", self.runtime), args.index(*wl_binds[0]))
                        self.assertLess(args.index(*wl_binds[0]), args.index("--remount-ro", self.runtime))
                        # Audio sockets in the same masked runtime dir still mount properly.
                        args.index("--ro-bind", self.runtime / "pipewire-0", self.runtime / "pipewire-0")

                        sandbox_proc.stdin.write("done\n")
                        sandbox_proc.stdin.flush()
                        self.assertEqual(sandbox_proc.wait(timeout=10), 0)
                    finally:
                        if sandbox_proc.poll() is None:
                            sandbox_proc.kill()
                        sandbox_proc.stdin.close()

                self.assertEqual(comp.wait(timeout=5), 0)
                self.assertEqual(list(self.runtime.glob("bwrap-runtime.*")), [])
            finally:
                if comp.poll() is None:
                    comp.terminate()
                    comp.wait(timeout=5)

        report = json.loads(report_file.read_text())
        self.assertEqual(
            report,
            {
                "created": True,
                "sandbox_engine": "org.nixos-config.bwrap",
                "app_id": "org.example.Probe",
                "instance_id": "inst-42",
                "committed": True,
                "close_open_at_commit": True,
                "close_open_during_client": True,
                "close_hup_observed": True,
                "accepted_clients": 1,
            },
        )

    def test_dbus_proxy_filtering_and_fd_lifecycle(self):
        wrapper = config["desktopPrimitives"]["dbus"]

        # 1. Unset or dead session bus socket skips D-Bus proxy cleanly.
        stale_sock = self.runtime / "stale-bus"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(stale_sock))
        s.close()
        for inactive_env in (
            {k: v for k, v in self.env.items() if k != "DBUS_SESSION_BUS_ADDRESS"},
            self.env | {"DBUS_SESSION_BUS_ADDRESS": f"unix:path={stale_sock},guid=00112233445566778899aabbccddeeff"},
        ):
            args_file = self.home / "dbus-inactive-args"
            out = invoke(
                [wrapper, "-c", 'printf "%s" "${DBUS_SESSION_BUS_ADDRESS:-unset}"'],
                cwd=self.repo,
                env=inactive_env | {"BWRAP_TEST_ARGS_OUT": str(args_file)},
                text=True,
                timeout=10,
            )
            self.assertEqual(out, "unset")
            _, inactive_args = self._read_recorded_args(args_file)
            self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", inactive_args.env)
            args_file.unlink()

        # 2. Live dbus-daemon + xdg-dbus-proxy filtering and --fd teardown.
        host_bus = self.runtime / "bus"
        dbus_addr = f"unix:path={host_bus},guid=0123456789abcdef0123456789abcdef"
        with subprocess.Popen(
            [
                config["dbusDaemon"],
                "--config-file",
                config["sandboxDbusSessionConf"],
                "--address",
                f"unix:path={host_bus}",
                "--nofork",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as daemon:
            try:
                deadline = time.monotonic() + 10
                while not host_bus.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(host_bus.exists())

                args_file = self.home / "dbus-live-args"
                payload = 'printf "%s\\n%s\\n" "$BWRAP_SANDBOX_DBUS_ADDRESS" "$DBUS_SESSION_BUS_ADDRESS"; read -r _'
                with subprocess.Popen(
                    [wrapper, "-c", payload],
                    cwd=self.repo,
                    env=self.env
                    | {
                        "DBUS_SESSION_BUS_ADDRESS": dbus_addr,
                        "BWRAP_TEST_ARGS_OUT": str(args_file),
                        "BWRAP_TEST_USE_BOUND_SOCKETS": "1",
                    },
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                ) as sandbox_proc:
                    try:
                        self.assertTrue(select.select([sandbox_proc.stdout], [], [], 10)[0])
                        sandbox_bus_env = sandbox_proc.stdout.readline().strip()
                        bound_bus_addr = sandbox_proc.stdout.readline().strip()
                        self.assertEqual(sandbox_bus_env, f"unix:path={self.runtime / 'bus'}")
                        proxy_sock_path = bound_bus_addr.removeprefix("unix:path=")
                        self.assertNotEqual(proxy_sock_path, str(host_bus))
                        self.assertTrue(Path(proxy_sock_path).is_socket())

                        _, args = self._read_recorded_args(args_file)
                        bus_bind = ("--ro-bind", proxy_sock_path, str(self.runtime / "bus"))
                        self.assertIn(bus_bind, args.options)
                        self.assertLess(args.index("--tmpfs", self.runtime), args.index(*bus_bind))
                        self.assertLess(args.index(*bus_bind), args.index("--remount-ro", self.runtime))

                        # Locate the live xdg-dbus-proxy child of sandbox_proc and check exact CLI args.
                        proxy_pid = None
                        proxy_cmdline = []
                        for proc_entry in Path("/proc").iterdir():
                            if not proc_entry.name.isdigit():
                                continue
                            try:
                                cmdline = (proc_entry / "cmdline").read_bytes().decode().removesuffix("\0").split("\0")
                            except OSError:
                                continue
                            if cmdline[:1] == [config["xdgDbusProxy"]] and proxy_sock_path in cmdline:
                                proxy_pid = int(proc_entry.name)
                                proxy_cmdline = cmdline
                                break
                        self.assertIsNotNone(proxy_pid, "xdg-dbus-proxy process not found")
                        self.assertTrue(proxy_cmdline[1].startswith("--fd="), proxy_cmdline)
                        self.assertEqual(proxy_cmdline[2:5], [dbus_addr, proxy_sock_path, "--filter"])
                        for expected_rule in (
                            "--talk=org.fcitx.Fcitx5",
                            "--talk=org.freedesktop.Notifications",
                            "--own=org.example.Probe",
                            "--call=org.freedesktop.portal.Desktop=*@/org/freedesktop/portal/desktop",
                            "--call=org.freedesktop.portal.Desktop=*@/org/freedesktop/portal/desktop/request/*",
                            "--call=org.freedesktop.portal.Desktop=*@/org/freedesktop/portal/desktop/session/*",
                            "--call=org.freedesktop.portal.Documents=*@/org/freedesktop/portal/documents",
                            "--call=org.freedesktop.portal.Documents=*@/org/freedesktop/portal/documents/*",
                            "--broadcast=org.freedesktop.portal.Desktop=org.freedesktop.portal.Settings.*@/org/freedesktop/portal/desktop",
                            "--broadcast=org.freedesktop.portal.Desktop=*@/org/freedesktop/portal/desktop/request/*",
                            "--broadcast=org.freedesktop.portal.Desktop=*@/org/freedesktop/portal/desktop/session/*",
                        ):
                            self.assertIn(expected_rule, proxy_cmdline)
                        self.assertNotIn("--talk=org.freedesktop.secrets", proxy_cmdline)

                        # Exercise live D-Bus policy enforcement through the proxy socket.
                        proxy_client_env = self.env | {"DBUS_SESSION_BUS_ADDRESS": bound_bus_addr}
                        gdbus = config["gdbus"]
                        own_ok = subprocess.run(
                            [
                                gdbus, "call", "--session", "--dest", "org.freedesktop.DBus",
                                "--object-path", "/org/freedesktop/DBus",
                                "--method", "org.freedesktop.DBus.RequestName",
                                "org.example.Probe", "0",
                            ],
                            env=proxy_client_env, capture_output=True, text=True, timeout=5,
                        )
                        self.assertEqual(own_ok.returncode, 0, own_ok.stderr)

                        # TALK-only name cannot be owned (AccessDenied); invisible name is hidden (ServiceUnknown).
                        talk_own_denied = subprocess.run(
                            [
                                gdbus, "call", "--session", "--dest", "org.freedesktop.DBus",
                                "--object-path", "/org/freedesktop/DBus",
                                "--method", "org.freedesktop.DBus.RequestName",
                                "org.fcitx.Fcitx5", "0",
                            ],
                            env=proxy_client_env, capture_output=True, text=True, timeout=5,
                        )
                        self.assertNotEqual(talk_own_denied.returncode, 0)
                        self.assertIn("AccessDenied", talk_own_denied.stderr)

                        invisible_denied = subprocess.run(
                            [
                                gdbus, "call", "--session", "--dest", "org.freedesktop.DBus",
                                "--object-path", "/org/freedesktop/DBus",
                                "--method", "org.freedesktop.DBus.RequestName",
                                "org.example.Forbidden", "0",
                            ],
                            env=proxy_client_env, capture_output=True, text=True, timeout=5,
                        )
                        self.assertNotEqual(invisible_denied.returncode, 0)
                        self.assertIn("ServiceUnknown", invisible_denied.stderr)

                        portal_allowed = subprocess.run(
                            [
                                gdbus, "call", "--session", "--dest", "org.freedesktop.portal.Desktop",
                                "--object-path", "/org/freedesktop/portal/desktop/request/1_2/token",
                                "--method", "org.freedesktop.DBus.Peer.Ping",
                            ],
                            env=proxy_client_env, capture_output=True, text=True, timeout=5,
                        )
                        self.assertNotIn("AccessDenied", portal_allowed.stderr)

                        portal_blocked = subprocess.run(
                            [
                                gdbus, "call", "--session", "--dest", "org.freedesktop.portal.Desktop",
                                "--object-path", "/org/freedesktop/portal/desktop/admin",
                                "--method", "org.freedesktop.DBus.Peer.Ping",
                            ],
                            env=proxy_client_env, capture_output=True, text=True, timeout=5,
                        )
                        self.assertIn("AccessDenied", portal_blocked.stderr)

                        sandbox_proc.stdin.write("done\n")
                        sandbox_proc.stdin.flush()
                        self.assertEqual(sandbox_proc.wait(timeout=10), 0)
                    finally:
                        if sandbox_proc.poll() is None:
                            sandbox_proc.kill()
                        sandbox_proc.stdin.close()

                # xdg-dbus-proxy must already be terminated and reaped when the wrapper returns.
                with self.assertRaises(ProcessLookupError):
                    os.kill(proxy_pid, 0)
                self.assertEqual(list(self.runtime.glob("bwrap-runtime.*")), [])
            finally:
                daemon.terminate()
                daemon.wait(timeout=5)

    def test_sealed_memfd_secret_environment_injection(self):
        wrapper = config["desktopPrimitives"]["secretEnv"]
        secret_bw = "bw-ultra-secret-session-token-999"
        secret_multi = "first line\nsecond=line with spaces"

        # 1. Active secret variables: sealed memfd, absent from bwrap cmdline, FD closed before exec.
        args_file = self.home / "secret-args"
        seals_file = self.home / "secret-seals.json"
        probe_script = (
            'python3 -c \'import json, os; '
            'fds = sorted(int(x) for x in os.listdir("/proc/self/fd")); '
            'print(json.dumps({"bw": os.environ.get("BW_SESSION"), '
            '"multi": os.environ.get("MULTI_LINE_SECRET"), "fds": fds}))\''
        )
        out = invoke(
            [wrapper, "-c", f"PATH={shlex.quote(os.environ['PATH'])} {probe_script}"],
            cwd=self.repo,
            env=self.env
            | {
                "BW_SESSION": secret_bw,
                "MULTI_LINE_SECRET": secret_multi,
                "BWRAP_TEST_ARGS_OUT": str(args_file),
                "BWRAP_TEST_SEALS_OUT": str(seals_file),
            },
            text=True,
            timeout=10,
        )
        raw_bwrap_bytes = args_file.read_bytes()
        self.assertNotIn(secret_bw.encode(), raw_bwrap_bytes)
        self.assertNotIn(b"first line", raw_bwrap_bytes)
        _, args = self._read_recorded_args(args_file)
        self.assertNotIn("BW_SESSION", args.env)
        self.assertNotIn("MULTI_LINE_SECRET", args.env)
        self.assertEqual(args.command[0], config["bwrapSecretEnv"])
        self.assertEqual(args.command[2], "--")

        seals_info = json.loads(seals_file.read_text())
        expected_seals = (
            fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SEAL
        )
        self.assertEqual(seals_info["seals"] & expected_seals, expected_seals)

        payload_state = json.loads(out)
        self.assertEqual(payload_state["bw"], secret_bw)
        self.assertEqual(payload_state["multi"], secret_multi)
        # Only stdin(0), stdout(1), stderr(2), plus os.listdir's own dirfd(3) may exist.
        self.assertNotIn(seals_info["fd"], [fd for fd in payload_state["fds"] if fd > 3])
        self.assertLessEqual(len(payload_state["fds"]), 4, payload_state["fds"])

        # 2. Unsealed memfd is rejected fail-closed by bwrap-secret-env.
        unsealed_fd = os.memfd_create("unsealed-test", os.MFD_ALLOW_SEALING)
        try:
            os.write(unsealed_fd, b"BW_SESSION=forged\0")
            os.lseek(unsealed_fd, 0, os.SEEK_SET)
            rejected = subprocess.run(
                [config["bwrapSecretEnv"], str(unsealed_fd), "--", "true"],
                pass_fds=(unsealed_fd,),
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("lacks required seals", rejected.stderr)
        finally:
            os.close(unsealed_fd)

        # 3. When secret variables are unset on host, no trampoline is injected.
        clean_env = {k: v for k, v in self.env.items() if k not in {"BW_SESSION", "MULTI_LINE_SECRET"}}
        unset_args_file = self.home / "secret-unset-args"
        invoke(
            [wrapper, "-c", 'test -z "${BW_SESSION+x}"'],
            cwd=self.repo,
            env=clean_env | {"BWRAP_TEST_ARGS_OUT": str(unset_args_file)},
            timeout=10,
        )
        _, unset_args = self._read_recorded_args(unset_args_file)
        self.assertEqual(unset_args.command[0], config["tini"])

    def test_private_xwayland_satellite_wrapper_and_init(self):
        # 1. Verify bwrap wrapper contracts when xwayland = true (auto-enables waylandSocket, keeps /tmp private).
        for key in ("xwayland", "xwaylandRwWork"):
            wrapper = config["desktopPrimitives"][key]
            _, _, argv = self.record(wrapper, cwd=self.repo)
            args = Arguments(argv[:-2])
            for flag in ("--bind", "--ro-bind"):
                self.assertNotIn((flag, "/tmp", "/tmp"), args.options)
            tmp_idx = args.index("--tmpfs", "/tmp")
            self.assertEqual(args.options[tmp_idx - 1], ("--perms", "01777"))
            for store_dep in (
                config["xwaylandSatellite"],
                config["fcitx5Gtk"],
                config["immodulesCache"],
                config["bwrapXwaylandInit"],
            ):
                store_root = str(Path(*Path(store_dep).parts[:4]))
                args.index("--ro-bind", store_root, store_root)
            self.assertEqual(
                args.command[:9],
                [
                    config["tini"],
                    "-g",
                    "--",
                    config["bwrapXwaylandInit"],
                    "--satellite",
                    config["xwaylandSatellite"],
                    "--immodules-cache",
                    config["immodulesCache"],
                    "--",
                ],
            )
        self.assertIn('"fcitx"', Path(config["immodulesCache"]).read_text())

        # Also verify TMPDIR=/tmp under scoped rwBinds=["$TMPDIR"] never mounts host /tmp when xwayland=true.
        old_tmp = self.env["TMPDIR"]
        self.env["TMPDIR"] = "/tmp"
        try:
            _, _, argv = self.record(config["desktopPrimitives"]["xwayland"], cwd=self.repo)
            xwl_tmp_args = Arguments(argv[:-2])
            for flag in ("--bind", "--ro-bind"):
                self.assertNotIn((flag, "/tmp", "/tmp"), xwl_tmp_args.options)
        finally:
            self.env["TMPDIR"] = old_tmp

        # 2. Live bwrap-xwayland-init test: .X11-unix 01777, 16-byte MIT-MAGIC-COOKIE-1 .Xauthority,
        # NOTIFY_SOCKET READY=1 wait, fixed DISPLAY/XAUTHORITY/GTK_IM_MODULE, and clean teardown.
        xwl_tmp = self.home / "private-tmp"
        xwl_tmp.mkdir(mode=0o700)
        wl_dummy = self.runtime / "wayland-0"
        wl_sock = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        wl_sock.bind(str(wl_dummy))

        sat_record = self.home / "satellite-record.json"
        mock_sat = self.home / "mock-xwayland-satellite"
        mock_sat.write_text(
            f"#!{sys.executable}\n"
            "import json, os, signal, socket, sys, time\n"
            "from pathlib import Path\n"
            f"record_path = Path({str(sat_record)!r})\n"
            f"x11_sock_path = Path({str(xwl_tmp / '.X11-unix/X0')!r})\n"
            "x11_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
            "if x11_sock_path.exists(): x11_sock_path.unlink()\n"
            "x11_sock.bind(str(x11_sock_path))\n"
            "x11_sock.listen(4)\n"
            "time.sleep(0.05)\n"
            "ready_ts = time.monotonic()\n"
            "record_path.write_text(json.dumps({\n"
            "    'pid': os.getpid(),\n"
            "    'argv': sys.argv[1:],\n"
            "    'xdg_runtime_dir': os.environ.get('XDG_RUNTIME_DIR'),\n"
            "    'wayland_display': os.environ.get('WAYLAND_DISPLAY'),\n"
            "    'wl_exists': (Path(os.environ['XDG_RUNTIME_DIR']) / os.environ['WAYLAND_DISPLAY']).exists(),\n"
            "    'ready_ts': ready_ts,\n"
            "}))\n"
            "notify = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)\n"
            "notify.sendto(b'READY=1\\n', os.environ['NOTIFY_SOCKET'])\n"
            "notify.close()\n"
            "signal.signal(signal.SIGTERM, lambda s, f: sys.exit(0))\n"
            "while True: time.sleep(0.2)\n"
        )
        mock_sat.chmod(0o700)

        cookies = []
        for _ in range(2):
            app_out = invoke(
                [
                    config["bwrapXwaylandInit"],
                    "--satellite",
                    str(mock_sat),
                    "--immodules-cache",
                    config["immodulesCache"],
                    "--tmp-dir",
                    str(xwl_tmp),
                    "--",
                    sys.executable,
                    "-c",
                    "import json, os, time; print(json.dumps({"
                    "'start_ts': time.monotonic(),"
                    "'DISPLAY': os.environ.get('DISPLAY'),"
                    "'XAUTHORITY': os.environ.get('XAUTHORITY'),"
                    "'GTK_IM_MODULE': os.environ.get('GTK_IM_MODULE'),"
                    "'GTK_IM_MODULE_FILE': os.environ.get('GTK_IM_MODULE_FILE'),"
                    "'NIXOS_OZONE_WL': os.environ.get('NIXOS_OZONE_WL'),"
                    "'WAYLAND_DISPLAY': os.environ.get('WAYLAND_DISPLAY'),"
                    "'NOTIFY_SOCKET': os.environ.get('NOTIFY_SOCKET'),"
                    "}))",
                ],
                cwd=self.repo,
                env=self.env | {"WAYLAND_DISPLAY": "wayland-0", "NIXOS_OZONE_WL": "1"},
                text=True,
                timeout=10,
            )
            app_info = json.loads(app_out)
            sat_info = json.loads(sat_record.read_text())

            # Satellite was invoked with exact flags and torn down before bwrap-xwayland-init returned.
            self.assertEqual(
                sat_info["argv"],
                [":0", "-nolisten", "local", "-nolisten", "tcp", "-auth", str(xwl_tmp / ".Xauthority")],
            )
            self.assertTrue(sat_info["wl_exists"])
            self.assertNotEqual(sat_info["xdg_runtime_dir"], str(self.runtime))
            self.assertGreaterEqual(app_info["start_ts"], sat_info["ready_ts"])
            with self.assertRaises(ProcessLookupError):
                os.kill(sat_info["pid"], 0)
            self.assertEqual(list(xwl_tmp.glob(".xwls-*")), [])

            # Verify .X11-unix mode 01777 and .Xauthority binary MIT-MAGIC-COOKIE-1 record.
            self.assertEqual((xwl_tmp / ".X11-unix").stat().st_mode & 0o7777, 0o1777)
            xauth_file = xwl_tmp / ".Xauthority"
            self.assertEqual(xauth_file.stat().st_mode & 0o777, 0o600)
            raw_xauth = xauth_file.read_bytes()
            self.assertEqual(len(raw_xauth), 45)
            (family,) = struct.unpack(">H", raw_xauth[:2])
            self.assertEqual(family, 0xFFFF)
            pos = 2
            fields = []
            for _ in range(4):
                (flen,) = struct.unpack(">H", raw_xauth[pos : pos + 2])
                pos += 2
                fields.append(raw_xauth[pos : pos + flen])
                pos += flen
            self.assertEqual(pos, len(raw_xauth))
            addr_b, num_b, name_b, cookie_b = fields
            self.assertEqual((addr_b, num_b, name_b, len(cookie_b)), (b"", b"0", b"MIT-MAGIC-COOKIE-1", 16))
            cookies.append(cookie_b)

            # Verify fixed application environment.
            self.assertEqual(app_info["DISPLAY"], f"unix:{xwl_tmp / '.X11-unix/X0'}")
            self.assertEqual(app_info["XAUTHORITY"], str(xauth_file))
            self.assertEqual(app_info["GTK_IM_MODULE"], "fcitx")
            self.assertEqual(app_info["GTK_IM_MODULE_FILE"], config["immodulesCache"])
            self.assertIsNone(app_info["NIXOS_OZONE_WL"])
            self.assertIsNone(app_info["WAYLAND_DISPLAY"])
            self.assertIsNone(app_info["NOTIFY_SOCKET"])

        self.assertNotEqual(cookies[0], cookies[1])

    def test_bwrap_desktop_package_wrapper(self):
        original = Path(config["fixture"])
        output = Path(config["desktopPrimitives"]["desktopPackage"])
        descriptors = {
            "share/applications/probe.desktop": [
                f'Exec="{output}/bin/sandbox-probe" --open %U',
                f"TryExec={output}/bin/optional",
                "Exec=/other/bin/sandbox-probe %F",
            ],
            "etc/xdg/autostart/probe.desktop": [
                f"Exec={output}/libexec/kdeconnectd --autostart",
                f"TryExec={output}/libexec/kdeconnectd",
            ],
            "share/dbus-1/services/probe.service": [f'Exec="{output}/libexec/kdeconnectd" --dbus'],
        }
        for rel_path, expected in descriptors.items():
            self.assertFalse((output / rel_path).is_symlink())
            for line in expected:
                self.assertIn(line, (output / rel_path).read_text().splitlines())
            self.assertNotIn(str(output), (original / rel_path).read_text())
        self.assertFalse((output / "bin/missing").exists())
        self.assertFalse((output / "libexec/missing").exists())

        _, _, probe_argv = self.record(output / "bin/sandbox-probe", "arg1")
        probe_args = Arguments(probe_argv[:-2])
        self.assertEqual(
            probe_args.command,
            [config["tini"], "-g", "--", f"{original}/bin/sandbox-probe", "two words", "arg1"],
        )
        self.assertEqual(probe_args.env["TZDIR"], f"{config['tzdata']}/share/zoneinfo")
        probe_args.index("--ro-bind", config["mesa"], config["mesa"])
        localtime = Path("/etc/localtime")
        if localtime.is_symlink() and "/zoneinfo/" in str(localtime.resolve()):
            resolved = str(localtime.resolve())
            zone_rel = resolved.rsplit("/zoneinfo/", 1)[1]
            zone_root = resolved[: -len(zone_rel) - 1]
            probe_args.index("--ro-bind", zone_root, "/etc/zoneinfo")
            probe_args.index("--symlink", f"/etc/zoneinfo/{zone_rel}", "/etc/localtime")
        self.assertIn("wayland-secctx-launch", (output / "bin/sandbox-probe").read_text())

        # Per-binary override disabled waylandSocket and changed extraArgs on libexec/kdeconnectd.
        self.assertNotIn("wayland-secctx-launch", (output / "libexec/kdeconnectd").read_text())
        _, _, daemon_argv = self.record(output / "libexec/kdeconnectd", "run")
        daemon_args = Arguments(daemon_argv[:-2])
        self.assertEqual(
            daemon_args.command,
            [config["tini"], "-g", "--", f"{original}/libexec/kdeconnectd", "--daemon", "run"],
        )

    def test_live_namespaces(self):
        probe = subprocess.run(["unshare", "--user", "true"], env=os.environ | {"LC_ALL": "C"},
                               capture_output=True, text=True)
        if (sys.argv[1:2] != ["--live-namespaces"] and probe.returncode == 1
                and probe.stderr.strip() == "unshare: unshare failed: Operation not permitted"):
            self.skipTest(probe.stderr.strip())
        probe.check_returncode()
        common = '''
set -eu
test "$LANG" = C.UTF-8
test -z "${BW_SESSION+x}"
test -r /etc/nsswitch.conf
test -x /bin/sh && test -x /bin/bash
test "$(id -u)" = "$(cut -d: -f3 /etc/passwd)"
test "$(id -g)" = "$(cut -d: -f3 /etc/group)"
hello >/dev/null
test "$(cat "$1")" = "fixture data"
'''
        host = '''
test "$(cat ordinary)" = fixture
for path in "$HOME/.ssh" "$HOME/backups" .secrets tmp/vps; do
  test -z "$(ls -A -- "$path")"
  if touch "$path/new" 2>/dev/null; then exit 1; fi
done
for path in keys.txt project.key "$HOME/.pki" "$HOME/.gemini" "$HOME/.git-credentials"; do
  test -c "$path"
  test ! -s "$path"
done
if touch "$HOME/new" 2>/dev/null; then exit 1; fi
test -z "${SSH_AUTH_SOCK+x}"
'''
        display, _ice, agent, _tmux, _kitty = self.ipc_sockets()
        host_user_ns = os.readlink("/proc/self/ns/user")
        host_net_ns = os.readlink("/proc/self/ns/net")
        scripts = {
            "hermetic": 'test ! -e ordinary && test ! -e "$HOME/input" && test -z "${SSH_AUTH_SOCK+x}"',
            "ro-host": host + 'test -s "$SSL_CERT_FILE"\nif touch new 2>/dev/null; then exit 1; fi',
            "ro-full": '''
for path in ordinary .secrets/data keys.txt project.key "$HOME/.ssh/config" "$HOME/backups/data" "$HOME/.git-credentials"; do
  test "$(cat "$path")" = fixture
done
test -L "$HOME/.git-credentials"
for socket in "$2" "$3" "$4"; do test ! -e "$socket"; done
test "$(readlink /proc/self/ns/user)" != "$5"
test "$(readlink /proc/self/ns/net)" != "$6"
test -s "$TERMINFO_DIRS/x/xterm-kitty"
test "$TMPDIR" = /run/bwrap-tmp
test "$(stat -c %a "$TMPDIR")" = 700
touch "$TMPDIR/private"
for path in "$HOME" . .secrets /tmp; do
  if touch "$path/ro-full-write" 2>/dev/null; then exit 1; fi
done
''',
            "rw-work": host + 'touch new "$HOME/Downloads/new"\nif touch .git/injected 2>/dev/null; then exit 1; fi',
            "scoped": '''
test "$(cat "$HOME/input")" = fixture
test "$(cat "$HOME/.ssh/config")" = fixture
test ! -e "$HOME/backups"
test ! -e .secrets/data
test "$(cat .secrets/granted)" = fixture
test -d "$XDG_RUNTIME_DIR/pulse"
test -S "$XDG_RUNTIME_DIR/pipewire-0"
test -n "$SSH_AUTH_SOCK"
touch "$TMPDIR/new" "$HOME/state with spaces/new"
''',
        }
        for mode, script in scripts.items():
            with self.subTest(mode=mode):
                extra = [display, agent, self.agent, host_user_ns, host_net_ns] if mode == "ro-full" else []
                invoke([config["real"][mode], "-c", common + script, "probe", config["storeFile"], *extra],
                       cwd=self.repo, env=self.env, timeout=20)
        link = self.home.parent / "linked-home"
        link.symlink_to(self.home, target_is_directory=True)
        missing = self.home / "synthetic/home"
        for home, script in ((missing, 'test -d "$HOME" && test -z "$(ls -A "$HOME")"'),
                             (link, 'test -L "$1" && test "$1" -ef "$HOME" && test "$(cat "$1/.ssh/config")" = fixture')):
            invoke([config["real"]["ro-full"], "-c", script, "probe", home],
                   cwd=self.repo, env=self.env | {"HOME": str(home)}, timeout=20)
        self.assertFalse(missing.exists())
        for path in (self.repo / "new", self.home / "Downloads/new", self.tmp / "new", self.home / "state with spaces/new"):
            self.assertTrue(path.is_file())
        if (self.home / ".gemini").is_symlink():
            (self.home / ".gemini").unlink()
        live_brain = self.home / ".gemini/antigravity-cli/brain/live-1"
        live_brain.mkdir(mode=0o700, parents=True)
        live_shot = live_brain / "shot.png"
        live_secret = live_brain / "secret.json"
        live_shot.write_text("png-bytes\n")
        live_secret.write_text("top-secret\n")
        invoke(
            [
                config["real"]["roFileArgs"],
                "-c",
                'set -eu; test "$(cat "$1")" = png-bytes; '
                'test ! -e "$(dirname "$1")/secret.json"; '
                'test ! -e "$2"; '
                'if touch "$1" 2>/dev/null; then exit 1; fi',
                "probe",
                str(live_shot),
                str(self.home / ".ssh/config"),
            ],
            cwd=live_brain,
            env=self.env,
            timeout=20,
        )
        key = self.repo / "link.key"
        key.symlink_to("ordinary")
        invoke([config["real"]["ro-host"], "-c", 'test -c link.key && test "$(cat ordinary)" = fixture'],
               cwd=self.repo, env=self.env, timeout=20)
        mounted = subprocess.run([config["real"]["rw-work"], "-c", "touch executed && test -c link.key"],
                                 cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(mounted.returncode, 0)
        self.assertIn(str(key), mounted.stderr)
        self.assertFalse((self.repo / "executed").exists())
        key.unlink()
        # Keep stdin open until we see EOF on stdout. A surviving sandbox would
        # still be blocked in the shell's read builtin after the supervisor died.
        script = '''
trap 'echo caught-TERM; exit 0' TERM
echo "$$ $PPID $(readlink /proc/self/ns/pid)"
read -r hold
exit 99
'''
        # Deliver TERM immediately after the real bwrap Popen, then hold its
        # return until the payload's trap is ready to observe the replay.
        release_read, release_write = os.pipe()
        self.addCleanup(os.close, release_read)
        self.addCleanup(os.close, release_write)
        (self.home / "sitecustomize.py").write_text(f'''
import os
import signal
import subprocess

spawn = subprocess.Popen
def signal_after_spawn(*args, **kwargs):
    process = spawn(*args, **kwargs)
    if process.args[0] == {config["bwrap"]!r}:
        signal.raise_signal(signal.SIGTERM)
        os.read({release_read}, 1)
    return process

subprocess.Popen = signal_after_spawn
''')
        for mode, actions in (
            ("hermetic", ("terminate", "killpg", "kill")),
            ("host-pid", ("terminate", "killpg", "kill")),
            ("host-pid-network", ("terminate",)),
            ("tool", ("terminate", "killpg", "early", "kill")),
        ):
            for action in actions:
                early = action == "early"
                with self.subTest(mode=mode, action=action), subprocess.Popen(
                    [config["real"][mode], "-c", script], cwd=self.repo, start_new_session=True,
                    env=self.env | {"PYTHONPATH": str(self.home)} if early else self.env,
                    pass_fds=(release_read,) if early else (),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                ) as proc:
                    try:
                        self.assertTrue(select.select([proc.stdout], [], [], 10)[0], "trap was not ready")
                        pid, parent, namespace = proc.stdout.readline().split()
                        if mode in ("hermetic", "tool"):
                            self.assertEqual(parent, "1")
                            self.assertNotEqual(namespace, os.readlink("/proc/self/ns/pid"))
                        else:
                            self.assertEqual(namespace, os.readlink("/proc/self/ns/pid"))
                            self.assertEqual(Path(f"/proc/{pid}/comm").read_text().strip(), "sandbox-probe")
                            self.assertIn(f"PPid:\t{parent}", Path(f"/proc/{pid}/status").read_text().splitlines())
                            self.assertIn(f"PPid:\t{proc.pid}", Path(f"/proc/{parent}/status").read_text().splitlines())
                        if early:
                            os.write(release_write, b"1")
                        elif action == "killpg":
                            os.killpg(proc.pid, signal.SIGTERM)
                        elif action == "terminate":
                            proc.terminate()
                        else:
                            proc.kill()
                        self.assertEqual(proc.wait(timeout=5), -signal.SIGKILL if action == "kill" else 0)
                        self.assertTrue(select.select([proc.stdout], [], [], 5)[0], "sandbox still holds stdout")
                        self.assertEqual(proc.stdout.readline(), "" if action == "kill" else "caught-TERM\n")
                    finally:
                        proc.kill()
                        proc.stdin.close()

        # At the outer exec, Bash/Python still have the default SIGTERM action.
        # Start the clock as soon as the supervisor can receive TERM. bwrap and
        # the payload run freely throughout, including during the readiness probe.
        # A forwarded environment value can also spell a bwrap option.
        env = self.env | {"TERM": "--as-pid-1"}
        for mode, action, delay, iteration in product(
            ("hermetic", "host-pid", "tool"), ("terminate", "killpg"), (0, 0.001, 0.005), range(3),
        ):
            with self.subTest(mode=mode, action=action, delay=delay, iteration=iteration), subprocess.Popen(
                [config["real"][mode], "-c", "sleep 60"], cwd=self.repo, env=env, start_new_session=True,
            ) as proc:
                try:
                    task = Path(f"/proc/{proc.pid}")
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and proc.poll() is None:
                        exe = (task / "exe").readlink().name
                        supervisor = exe.startswith("python") if mode == "tool" else exe.endswith("-bwrap-exec")
                        if supervisor:
                            field = b"SigCgt:" if mode == "tool" else b"SigBlk:"
                            mask = next(line.split()[1] for line in (task / "status").read_bytes().splitlines()
                                        if line.startswith(field))
                            if int(mask, 16) & (1 << (signal.SIGTERM - 1)):
                                break
                        time.sleep(0.0005)
                    else:
                        self.fail(f"supervisor did not arm SIGTERM (exit {proc.poll()})")
                    if delay:
                        time.sleep(delay)
                    if action == "terminate":
                        proc.terminate()
                    else:
                        os.killpg(proc.pid, signal.SIGTERM)
                    self.assertEqual(proc.wait(timeout=5), 128 + signal.SIGTERM)
                finally:
                    proc.kill()

        winch_script = '''
trap 'echo caught-WINCH; exit 0' WINCH
echo ready
while true; do sleep 0.05; done
'''
        for mode in ("hermetic", "host-pid"):
            with self.subTest(winch_mode=mode), subprocess.Popen(
                [config["real"][mode], "-c", winch_script], cwd=self.repo, env=self.env,
                start_new_session=True, stdout=subprocess.PIPE, text=True,
            ) as proc:
                try:
                    self.assertTrue(select.select([proc.stdout], [], [], 10)[0], "WINCH trap not ready")
                    self.assertEqual(proc.stdout.readline().strip(), "ready")
                    os.kill(proc.pid, signal.SIGWINCH)
                    self.assertEqual(proc.wait(timeout=5), 0)
                    self.assertEqual(proc.stdout.readline().strip(), "caught-WINCH")
                finally:
                    proc.kill()

        with subprocess.Popen([config["real"]["hermetic"], "-c", "cat"], cwd=self.repo, env=self.env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            try:
                proc.stdin.write("❌🧙中文\n".encode())
                proc.stdin.flush()
                self.assertTrue(select.select([proc.stdout], [], [], 10)[0])
                self.assertEqual(proc.stdout.readline(), "❌🧙中文\n".encode())
            finally:
                proc.stdin.close()
                proc.wait(timeout=10)
            self.assertEqual(proc.returncode, 0)

        workflow = self.repo / ".github/workflows/ci.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text(
            "name: ci\non: push\njobs:\n  lint:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: printf '%s\\n' ok\n"
        )
        net_dir = self.repo / "tmp/devtools/network"
        net_dir.mkdir(parents=True)
        (net_dir / "config.json").write_text('{"log":{"level":"warn"}}\n')
        (self.repo / "sample.nix").write_text("{ }\n")
        invoke([config["realDevTools"]["actionlint"]], cwd=self.repo, env=self.env, timeout=20)
        invoke(
            [config["realDevTools"]["singBox"], "check", "-c", "tmp/devtools/network/config.json"],
            cwd=self.repo,
            env=self.env,
            timeout=20,
        )
        oranc_help = invoke([config["realDevTools"]["oranc"], "--help"], cwd=self.repo, env=self.env, text=True, timeout=20)
        self.assertIn("oranc", oranc_help.lower())
        invoke([config["realDevTools"]["nixfmt"], "--check", "sample.nix"], cwd=self.repo, env=self.env, timeout=20)


if __name__ == "__main__":
    if sys.argv[1:] == ["--bat-pager"]:
        print(json.dumps(check_bat_pager(["bat"], cwd=Path.cwd(), env=os.environ)))
    elif sys.argv[1:2] == ["--live-namespaces"]:
        config = json.loads(Path(sys.argv[2]).read_text())
        result = unittest.TextTestRunner(verbosity=2).run(Sandbox("test_live_namespaces"))
        if result.skipped or not result.wasSuccessful():
            raise SystemExit(1)
    else:
        checks = runpy.run_path(str(Path(__file__).resolve().parents[1] / "upgrade.py"))["checks"]
        config = json.loads(Path(sys.argv.pop(1)).read_text())
        checks.run_tests("sandbox", allowed_skip=Sandbox("test_live_namespaces").id(), verbosity=2)
