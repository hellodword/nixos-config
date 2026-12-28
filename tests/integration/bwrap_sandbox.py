"""Exercise the generated sandbox entry points with an isolated home and checkout."""

import errno
import fcntl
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
            if stream:
                text = stream.decode(errors="replace") if isinstance(stream, bytes) else stream
                if text.strip():
                    parts.append(text.strip())
        raise AssertionError(f"command {command!r} exited {result.returncode}" + (f":\n{'\n'.join(parts)}" if parts else ""))
    return result.stdout


def invoke_pty(command, *, input_text, cwd, env, input_after=None, timeout=20):
    master, slave = pty.openpty()
    pending = input_text.encode()
    ready = input_after is None
    chunks = []
    try:
        termios.tcsetwinsize(slave, (24, 80))
        with subprocess.Popen(
            command, stdin=slave, stdout=slave, stderr=slave, cwd=cwd, env=env,
            start_new_session=True, preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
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
                    raise AssertionError(f"command {command!r} timed out:\n{b''.join(chunks).decode(errors='replace')}")
                readable, writable, _ = select.select([master], [master] if (pending and ready) else [], [], min(remaining, 0.2))
                if writable and pending:
                    try:
                        pending = pending[os.write(master, pending):]
                    except BlockingIOError:
                        pass
                done = False
                while readable or (not pending and proc.poll() is not None and select.select([master], [], [], 0)[0]):
                    readable = False
                    try:
                        data = os.read(master, 4096)
                    except OSError as exc:
                        if exc.errno in (errno.EIO, errno.EAGAIN):
                            done = exc.errno == errno.EIO
                            break
                        raise
                    if not data:
                        done = True
                        break
                    chunks.append(data)
                    if not ready and input_after in b"".join(chunks):
                        ready = True
                if done or (not pending and proc.poll() is not None):
                    break
            returncode = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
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
    return ("\x1b[?1049h" in output and "\x1b[?1049l" in output and "kitty pager line 001" in output
            and "kitty pager line 100" not in output and "terminal is not fully functional" not in output.lower())


class Arguments:
    """Decode the mount and environment operations before bwrap's command separator."""

    def __init__(self, argv):
        boundary = argv.index("--")
        self.command = argv[boundary + 1:]
        self.options = []
        values = iter(argv[:boundary])
        pairs = {"--bind", "--ro-bind", "--dev-bind", "--symlink", "--setenv", "--ro-bind-data"}
        single = {"--cap-drop", "--tmpfs", "--proc", "--dev", "--dir", "--perms",
                  "--remount-ro", "--chdir", "--info-fd", "--seccomp", "--args"}
        for flag in values:
            count = 2 if flag in pairs else int(flag in single)
            self.options.append((flag, *(next(values) for _ in range(count))))
        self.env = dict(op[1:] for op in self.options if op[0] == "--setenv")

    def index(self, *option):
        return self.options.index(tuple(map(str, option)))


class Sandbox(unittest.TestCase):
    def setUp(self):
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
                     self.repo / "tmp/vps/data", self.repo / "keys.txt", self.repo / "project.key"):
            path.write_text("fixture\n")
        (self.home / ".git-credentials").symlink_to("input")
        (self.home / ".pki").symlink_to("absent-target")
        (self.home / ".gemini").symlink_to("backups")
        self.agent = self.runtime / "agent"
        for path in (self.agent, self.runtime / "pipewire-0"):
            self.enterContext(socket.socket(socket.AF_UNIX)).bind(str(path))
        self.env = {
            "HOME": str(self.home), "TMPDIR": str(self.tmp), "XDG_RUNTIME_DIR": str(self.runtime),
            "SSH_AUTH_SOCK": str(self.agent), "BW_SESSION": "synthetic-session",
            "TERM": "xterm", "COLORTERM": "truecolor", "NO_COLOR": "",
            "TERMINFO": str(self.home / "host-database"), "TERMINFO_DIRS": str(self.home / "host-search-path"),
            "PATH": os.environ["PATH"],
        }

    def record(self, command, *args, cwd=None, env=None):
        with subprocess.Popen([str(command), *args], cwd=cwd or self.repo, env=env or self.env, stdout=subprocess.PIPE) as proc:
            data, _ = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 0, command)
        parent, *argv = data.decode().removesuffix("\0").split("\0")
        return proc.pid, int(parent), argv

    def wrapper(self, mode, cwd=None):
        production = Path(config["real"][mode]).read_text()
        self.assertIn("-bwrap-exec", production)
        self.assertIn(config["bwrap"], production)
        if mode in ("hermetic", "host-pid", "host-pid-network"):
            self.assertNotIn("sandbox.py", production)
        else:
            self.assertIn("sandbox.py", production)
        pid, parent, argv = self.record(config["recorded"][mode], "-c", "echo two words", "", cwd=cwd)
        self.assertEqual(pid, parent)
        passwd, group = argv[-2:]
        home = str(Path(self.env["HOME"]).resolve())
        self.assertEqual(passwd.split(":")[2:], [str(os.getuid()), str(os.getgid()), "", home, "/bin/sh"])
        self.assertEqual(group.split(":")[2:], [str(os.getgid()), ""])
        args = Arguments(argv[:-2])
        private_pid = not mode.startswith("host-pid")
        init = [config["tini"], "-g", "--"] if private_pid else []
        self.assertEqual(args.command, [*init, f'{config["fixture"]}/bin/sandbox-probe', "--noprofile", "--norc", "-c", "echo two words", ""])
        self.assertEqual(("--as-pid-1",) in args.options, private_pid)
        tini_package = str(Path(config["tini"]).parents[1])
        self.assertNotIn(str(Path(config["tini"]).parent), args.env["PATH"].split(":"))
        self.assertTrue(any(op[0] == "--info-fd" and int(op[1]) > 4 for op in args.options))
        self.assertTrue(any(op[0] == "--seccomp" and int(op[1]) > 4 for op in args.options))
        self.assertEqual(args.options[-1], ("--remount-ro", "/"))
        for option in (("--unshare-user",), ("--disable-userns",), ("--cap-drop", "ALL"),
                       ("--new-session",), ("--clearenv",), ("--tmpfs", "/"), ("--proc", "/proc"),
                       ("--dev", "/dev"), ("--ro-bind-data", "3", "/etc/passwd"), ("--ro-bind-data", "4", "/etc/group")):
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
                payload = args.command[3:]
                self.assertEqual(Path(payload[0]).name, "qrencode")
                options = payload[1:-2]
                output = invoke(payload, input=b"fixture\n", cwd=self.repo, env=self.env, timeout=10)
                png = output.startswith(b"\x89PNG\r\n\x1a\n")
                formatted = (not png and bool(re.search("[▀▄█]", output.decode()))) if key == "qrencode" else png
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
        with subprocess.Popen(command, cwd=self.repo, env=env) as server:
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    self.assertIsNone(server.poll())
                    listeners = {
                        local.split(":")[0]
                        for line in Path("/proc/net/tcp").read_text().splitlines()[1:]
                        for _, local, _, state, *_ in [line.split()]
                        if state == "0A" and int(local.split(":")[1], 16) == port
                    }
                    if listeners:
                        self.assertEqual(listeners, {"0100007F"})
                        break
                    time.sleep(0.05)
                else:
                    self.fail(f"adb did not listen on port {port}")
                devices = invoke([*client, "devices"], env=env, cwd=self.repo, text=True, timeout=10)
                checks.expect("List of devices attached" in devices.splitlines(), "adb", "devices")
            finally:
                server.terminate()
                server.wait(timeout=5)

    def intercept_bwrap(self, wrapper, *command, setup=""):
        mock_bwrap = self.home / "mock-bwrap"
        mock_bwrap.write_text(f'#!/bin/sh\nprintf "%s\\0" {shlex.quote(config["bwrap"])} "$@"\n')
        mock_bwrap.chmod(0o700)
        driver = setup + rf'''
function exec {{
  (( $# )) || return 0
  if [[ ${{2:-}} == *sandbox.py ]]; then
    command "$1" "$2" "$3" "$4" {shlex.quote(str(mock_bwrap))} "${{@:6}}"
  elif [[ ${{2:-}} == {config["bwrap"]} ]]; then
    printf '%s\0' "${{@:2}}"
  else
    local launcher=$1; shift; source "$launcher" "$@"
  fi
}}
launcher=$1; shift; source "$launcher" "$@"
'''
        data = invoke(["bash", "-c", driver, "wrapper-test", wrapper, *command], cwd=self.repo, env=self.env, timeout=10)
        return data.decode().removesuffix("\0").split("\0")

    def test_adb_wrapper(self):
        wrapper = config["adbWrapper"]
        for args in (["-a"], ["-H", "localhost"], ["-P", "5038"], ["-L", "tcp:localhost:5038"], ["server"], ["nodaemon"], ["fork-server"]):
            result = subprocess.run([wrapper, *args], cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 2)
            checks.expect("adb-server.service" in result.stderr, "adb", "service diagnostic")

        self.env["ADB_SERVER_SOCKET"] = "tcp:127.0.0.1:5038"
        systemctl = rf'''
function {config["systemctl"]} {{
  [[ -d $HOME/.android && $(stat -c %a "$HOME/.android") == 700 ]] || return 1
  printf '%s\0' "$@"
}}
'''
        socket_spec, state = "tcp:127.0.0.1:5037", self.home / ".android"
        start = ["--user", "start", "adb-server.service"]
        for command, service_args in ((["keygen", str(state / "test key")], []), (["start-server"], start), (["devices"], start)):
            if state.exists():
                state.rmdir()
            calls = self.intercept_bwrap(wrapper, *command, setup=systemctl)
            if command == ["start-server"]:
                checks.expect(calls == start, "adb", "start-server")
                continue
            boundary = calls.index(config["bwrap"])
            checks.expect(calls[:boundary] == service_args, "adb", command[0])
            args = Arguments(calls[boundary + 1:])
            self.assertEqual(args.command, [config["tini"], "-g", "--", config["adb"], "-L", socket_spec, *command])
            self.assertEqual(args.env["ADB_SERVER_SOCKET"], socket_spec)

    def test_bat_paging(self):
        self.env["TERM"] = "xterm-kitty"
        bwrap, *argv = self.intercept_bwrap(config["bat"])
        self.assertEqual(bwrap, config["bwrap"])
        args = Arguments(argv)
        args.index("--ro-bind", "/nix/store", "/nix/store")
        checks.expect(args.env.get("TERM") == self.env["TERM"], "pager", "TERM")
        self.assertEqual(args.env["TERMINFO_DIRS"], f'{config["terminfo"]}/share/terminfo')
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
                    self.assertFalse(any(op[0] in ("--bind", "--dev-bind") for op in args.options))
                    self.assertEqual(args.env["TMPDIR"], "/run/bwrap-tmp")
                    self.assert_directory_mask(args, self.runtime, args.index("--ro-bind", "/tmp", "/tmp"))
                    continue
                base = args.index("--ro-bind", self.home, self.home)
                work = base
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
                    self.assertEqual(args.env["SSL_CERT_FILE"], "/etc/ssl/certs/ca-certificates.crt")
                for path in (self.home / ".ssh", self.home / "backups"):
                    self.assert_directory_mask(args, path, base)
                for path in (self.repo / ".secrets", self.repo / "tmp/vps"):
                    self.assert_directory_mask(args, path, work)
                for path in (self.repo / "keys.txt", self.repo / "project.key", self.home / ".pki", self.home / ".gemini", self.home / ".git-credentials"):
                    self.assertLess(work, args.index("--ro-bind", "/dev/null", path))

    def test_working_directories_and_socket_masks(self):
        (self.home / ".config").mkdir()
        for cwd in (self.home, self.home / ".config", self.home / ".ssh", self.repo / ".secrets", self.repo / "tmp/vps"):
            self.env["TMPDIR"] = str(cwd)
            args = self.wrapper("rw-work", cwd=cwd)
            self.assertNotIn(("--bind", str(cwd), str(cwd)), args.options)
            self.assertEqual(args.env["TMPDIR"], "/tmp")

        external = self.runtime.parent / "external-work"
        external.mkdir()
        self.env["TMPDIR"] = str(self.runtime)
        for mode, flag in (("ro-host", "--ro-bind"), ("rw-work", "--bind")):
            args = self.wrapper(mode, cwd=external)
            args.index(flag, external, external)
            self.assert_directory_mask(args, self.runtime, args.index(flag, "/tmp", "/tmp"))

        missing = self.home / "synthetic/home"
        self.env["HOME"] = str(missing)
        args = self.wrapper("ro-full", cwd=external)
        self.assertLess(args.index("--tmpfs", missing.parent), args.index("--dir", missing))
        self.assertFalse(missing.exists())
        self.env["HOME"] = str(self.home)

        display, ice, agent, tmux, kitty = self.ipc_sockets()
        del self.env["XDG_RUNTIME_DIR"]
        self.env["TMPDIR"] = "/tmp"
        for mode, flag in (("ro-host", "--ro-bind"), ("rw-work", "--bind"), ("scoped", "--bind"), ("ro-full", "--ro-bind")):
            args = self.wrapper(mode)
            base = args.index(flag, "/tmp", "/tmp")
            for masked_dir in (agent.parent, display.parents[1], ice, tmux.parent):
                self.assert_directory_mask(args, masked_dir, base)
            self.assertLess(base, args.index("--ro-bind", "/dev/null", kitty))

    def ipc_sockets(self):
        for fixed in (Path("/tmp/.X11-unix"), Path("/tmp/.ICE-unix")):
            try:
                fixed.mkdir()
            except FileExistsError:
                pass
            else:
                self.addCleanup(fixed.rmdir)
        display = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp/.X11-unix"))) / "X0"
        agent = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp", prefix="ssh-"))) / "agent"
        tmux = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp", prefix="tmux-"))) / "default"
        kitty = Path(f"/tmp/kitty-sandbox-test-{os.getpid()}-{time.monotonic_ns()}")
        for path in (display, agent, tmux, kitty):
            self.enterContext(socket.socket(socket.AF_UNIX)).bind(str(path))
        self.addCleanup(kitty.unlink, missing_ok=True)
        return display, Path("/tmp/.ICE-unix"), agent, tmux, kitty

    def test_git_worktree_protection_and_scoped_grants(self):
        bare = self.home / "dev/bare.git"
        invoke(["git", "init", "--bare", "--quiet", bare])
        bare_wt = bare / "worktrees/linked"
        bare_wt.mkdir(parents=True)
        (bare_wt / "commondir").write_text("../..\n")
        worktree = self.home / "dev/linked-worktree"
        worktree.mkdir()
        (worktree / ".git").write_text(f"gitdir: {bare_wt}\n")

        args = self.wrapper("rw-work", cwd=self.repo)
        dev_bind = args.index("--bind", self.home / "dev", self.home / "dev")
        for git_path in (self.repo / ".git", worktree / ".git", bare):
            self.assertLess(dev_bind, args.index("--ro-bind", git_path, git_path))

        # Scoped grants, audio inside masked runtime, and nested grants inside masked dir.
        (self.home / ".gnupg").mkdir()
        args = self.wrapper("scoped")
        for path in (self.home / "input", self.home / ".ssh/config", self.home / ".gnupg",
                     self.runtime / "pulse", self.runtime / "pipewire-0", self.repo):
            args.index("--ro-bind", path, path)
        state = self.home / "state with spaces"
        self.assertEqual(state.stat().st_mode & 0o777, 0o700)
        args.index("--bind", state, state)
        self.assertIn(("--ro-bind", str(self.repo / ".secrets/granted"), str(self.repo / ".secrets/granted")),
                      args.options[args.index("--tmpfs", self.repo / ".secrets") + 1:])
        self.assertEqual(args.env["FIXED_VALUE"], "declared $value")

        outer = self.home / ".codex"
        checkout = outer / "checkout"
        inner = checkout / ".secrets"
        inner.mkdir(parents=True)
        (checkout / ".git").mkdir()
        granted = inner / "granted"
        granted.symlink_to(self.home / "input")
        nested_args = self.wrapper("scoped-nested-grants", cwd=checkout)
        self.assertLess(nested_args.index("--tmpfs", outer), nested_args.index("--ro-bind", checkout, checkout))
        self.assertLess(nested_args.index("--tmpfs", inner), nested_args.index("--ro-bind", granted, granted))

        # Sensitive logical $PWD symlink alias must not grant writable $PWD.
        alias = self.home / ".ssh/checkout"
        alias.symlink_to(self.repo, target_is_directory=True)
        self.env["PWD"] = str(alias)
        alias_args = self.wrapper("scoped-rw-cwd", cwd=self.repo)
        self.assertNotIn(("--bind", str(self.repo), str(self.repo)), alias_args.options)

    def test_tool_and_restic_policies(self):
        wrangler = f'{config["wrangler"]}/bin/wrangler'
        _, _, argv = self.record(wrangler, "--help")
        Arguments(argv).index("--dir", self.repo)
        marker = self.repo / "wrangler.toml"
        marker.touch()
        _, _, argv = self.record(wrangler, "deploy")
        wargs = Arguments(argv)
        self.assertLess(wargs.index("--tmpfs", self.repo), wargs.index("--ro-bind", self.repo / "ordinary", self.repo / "ordinary"))
        wargs.index("--bind", self.repo / ".wrangler", self.home / ".config/.wrangler")
        marker.unlink()

        tool = f'{config["tool"]}/bin/sandbox-probe'
        (self.repo / "probe.toml").touch()
        _, _, argv = self.record(tool)
        targs = Arguments(argv)
        targs.index("--ro-bind", self.home / "input", self.home / "input")
        targs.index("--bind", self.home / "Downloads", self.home / "Downloads")
        self.assert_directory_mask(targs, self.repo / "private", targs.index("--tmpfs", self.repo))
        self.assertEqual(targs.env["SSH_AUTH_SOCK"], str(self.agent))

        # Colmena policy + SSH forwarding.
        vps = self.repo / "tmp/vps"
        for name in ("secrets", "subscriptions"):
            (vps / name).mkdir()
        self.env.update(NIX_CONFIG="warn-dirty = false", SSH_CONFIG_FILE=str(self.home / ".ssh/config"))
        _, _, argv = self.record(config["colmena"], "eval")
        cargs = Arguments(argv)
        cargs.index("--share-net")
        grant = cargs.index("--ro-bind", vps, vps)
        for name in ("secrets", "subscriptions"):
            self.assert_directory_mask(cargs, vps / name, grant)
        self.assertEqual(shutil.which("nc", path=cargs.env["PATH"]), config["netcat"])

        # Restic host PID & cacheDirEnv.
        shell_cache = self.repo / "tmp/.cache/nixos-config-tools/shell/cache"
        shell_cache.mkdir(parents=True)
        for cache_root, expected in ((self.home / ".cache", "/run/bwrap-cache"), (shell_cache, str(shell_cache))):
            cache_root.mkdir(exist_ok=True)
            self.env["XDG_CACHE_HOME"] = str(cache_root)
            _, _, argv = self.record(config["restic"], "snapshots")
            rargs = Arguments(argv[:-2])
            self.assertNotIn(("--unshare-all",), rargs.options)
            self.assertEqual(rargs.env["XDG_CACHE_HOME"], expected)

        # static_etc_mounts unit check.
        static_etc_mounts = runpy.run_path(config["sandboxSource"])["static_etc_mounts"]
        etc, store = self.runtime.parent / "etc", self.runtime.parent / "nix/store"
        ssh, static, tree, pkg, cfg = etc / "ssh", etc / "static", store / "system-etc/etc", store / "pkg", store / "cfg"
        for path in (ssh, tree / "ssh", pkg / "defaults", cfg):
            path.mkdir(parents=True)
        static.symlink_to(tree)
        (cfg / "client.conf").touch()
        (pkg / "defaults/client.conf").symlink_to(cfg / "client.conf")
        (tree / "ssh/client.d").symlink_to(pkg / "defaults")
        (ssh / "client.d").symlink_to("../static/ssh/client.d")
        self.assertEqual(static_etc_mounts(ssh, static, store), {static, pkg, cfg})

    def bash_prompts(self, *commands, **env):
        literal = r"项目 $dollar\backslash\$dollar `true` $(>RAN)"
        cwd = self.home / (literal + " ctl\x01\x02\n\x1b[2J")
        cwd.mkdir(exist_ok=True)
        for stale in ("status", "visits"):
            (self.home / stale).unlink(missing_ok=True)
        rc = self.home / "prompt.bash"
        rc.write_text(
            'PROMPT_COMMAND=(\'printf "%s\\n" "$?" >> "$HOME/status"\')\n'
            "unset EPOCHREALTIME\nEPOCHREALTIME=100.900000\ntailscale() { :; }\n"
            f"bash_init={shlex.quote(config['bashInit'])}\nsource \"$bash_init\"\nshopt -q promptvars || exit 1\n"
        )
        zoxide = self.home / "zoxide"
        zoxide.write_text(f'#!{shutil.which("bash")}\nprintf "%s\\n" "$@" "$BW_SESSION" >> "$HOME/visits"\n')
        zoxide.chmod(0o700)
        run_env = self.env | env | {"LANG": "C.UTF-8", "dollar": "EXPANDED", "PATH": f'{self.home}:{self.env["PATH"]}'}
        lines = (*commands, "exit 0")
        output = invoke_pty(["bash", "--noprofile", "--rcfile", str(rc), "-i"], input_text="\n".join(lines) + "\n", cwd=cwd, env=run_env)
        self.assertNotIn(run_env["BW_SESSION"], output + (self.home / "visits").read_text())
        reports = re.findall(r"\x1b\]7;(file://[^\a\x1b]+)", output)
        checks.expect(str(cwd) in [unquote(urlsplit(uri).path) for uri in reports], "marks", "working directory")
        plain = re.sub(r"\x1b\[[\d;]*m", "", output)
        prompts = re.findall(r"133;A(?:\a|\x1b\\)(.*?)❯", plain, re.S)
        if not checks.expect(len(prompts) == len(lines), "marks", "prompt boundaries"):
            prompts = []
        self.assertFalse(any(self.home.rglob("RAN")))
        statuses = (self.home / "status").read_text().split()
        command_mark = "133;C;cmdline=" if "KITTY_INSTALLATION_DIR" in env else "133;C"
        checks.expect(output.count(command_mark) == sum(bool(line) for line in lines)
                      and re.findall(r"133;D;(\d+)", output) == statuses, "marks", "command lifecycle")
        return statuses, prompts

    def test_bash_prompt_and_bw_session(self):
        statuses, prompts = self.bash_prompts(
            'source "$bash_init" && false | true', "set -o pipefail; false | true",
            "EPOCHREALTIME=104.050000; (exit 7)", "", "EPOCHREALTIME=100.000000",
            KITTY_INSTALLATION_DIR=config["kittyDir"], TERM="xterm-kitty",
        )
        self.assertEqual(statuses, ["0", "0", "1", "7", "7", "0"])
        if prompts:
            initial, pipeline, failed, slow, empty, recovered = prompts
            checks.expect("exit " not in initial + pipeline + recovered and "exit 1" in failed
                          and "exit 7" in slow and "took 3s" in slow
                          and "took " not in initial + pipeline + failed + empty + recovered, "prompt")

        branch = "topic/$(>RAN)"
        git = ["git", "-C", self.repo]
        invoke([*git, "symbolic-ref", "HEAD", f"refs/heads/{branch}"], env=self.env)
        invoke([*git, "remote", "add", "laptop-git-backup", self.home], env=self.env)
        invoke([*git, "remote", "set-url", "--push", "laptop-git-backup", self.home / "backups/target"], env=self.env)
        trace = self.home / "git-trace"
        statuses, prompts = self.bash_prompts(
            f'source "$bash_init" && cd {shlex.quote(str(self.repo / "nested"))}',
            'test -s "$GIT_TRACE2_EVENT" && mkdir "$HOME/backups/target"',
            "BW_SESSION=; git -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm first --allow-empty && git switch -q --detach",
            'rmdir "$HOME/backups/target"', "cd ~",
            VTE_VERSION="8401", GIT_TRACE2_EVENT=str(trace), GIT_TRACE2_ENV_VARS="BW_SESSION",
        )
        self.assertEqual(statuses, ["0"] * 6)
        revision = invoke([*git, "rev-parse", "--short", "HEAD"], env=self.env, text=True).strip()
        if prompts:
            special, worktree, available, detached, missing, home = prompts
            checks.expect("~/dev/project with spaces/nested" in worktree and f" {branch}" in worktree
                          and revision in detached and branch not in detached, "git", "branch")
            checks.expect("[NO BACKUP]" in worktree and "[NO BACKUP]" in missing
                          and "[NO BACKUP]" not in special + available + detached + home, "git", "backup")
            checks.expect("[BW]" in available and "[BW]" not in detached + missing + home, "git", "session")

        # Unexported BW_SESSION via bw-unlock / bw-lock shell helpers.
        mock_bin, bw_log, child_probe = self.home / "bw-mock-bin", self.home / "bw-calls.jsonl", self.home / "child-env.txt"
        mock_bin.mkdir()
        for tool_name in ("bw", "zoxide", "tailscale"):
            stub = mock_bin / tool_name
            stub.write_text(
                (f"#!{sys.executable}\nimport json, os, pathlib, sys\n"
                 f"pathlib.Path({str(bw_log)!r}).open('a').write(json.dumps({{'argv': sys.argv[1:], 'bw': os.environ.get('BW_SESSION')}}) + '\\n')\n"
                 "if sys.argv[1:] == ['unlock', '--raw']: print('bw-ephemeral-token-77')\n")
                if tool_name == "bw" else "#!/bin/sh\nexit 0\n"
            )
            stub.chmod(0o700)
        rc = self.home / "bw-session.bash"
        rc.write_text(f'source {shlex.quote(config["bashInit"])}\n')
        clean_env = {k: v for k, v in self.env.items() if k != "BW_SESSION"} | {"LANG": "C.UTF-8", "PATH": f"{mock_bin}:{self.env['PATH']}", "VTE_VERSION": "8401"}
        cmds = ("bw-unlock", f'python3 -c "import os, pathlib; pathlib.Path({str(child_probe)!r}).write_text(repr(os.environ.get(\'BW_SESSION\')))"', "bw list items", "bw-lock", "exit 0")
        out = invoke_pty(["bash", "--noprofile", "--rcfile", str(rc), "-i"], input_text="\n".join(cmds) + "\n", cwd=self.home, env=clean_env)
        self.assertNotIn("bw-ephemeral-token-77", out)
        self.assertEqual(child_probe.read_text(), "None")
        self.assertEqual([json.loads(line) for line in bw_log.read_text().splitlines()], [
            {"argv": ["unlock", "--raw"], "bw": None},
            {"argv": ["list", "items"], "bw": "bw-ephemeral-token-77"},
            {"argv": ["lock"], "bw": "bw-ephemeral-token-77"},
        ])

    def test_production_desktop_packages_and_rewrites(self):
        root, recorded_root = Path(config["userPackages"]), Path(config["recordedDesktopPackages"])
        self.assertEqual(config["mimeDefaults"]["image/png"], ["imv.desktop"])
        self.assertIn('user_pref("network.trr.mode", 5);', config["firefoxDirectUserJs"])
        self.assertIn("Hidden=true", config["kdeconnectAutostartMask"].splitlines())

        free_bins = ("firefox", "imv", "imv-wayland", "imv-dir", "libreoffice", "soffice", "bitwarden", "bw", "mpv",
                     "sqlitebrowser", "remmina", "remmina-file-wrapper", "kdeconnectd", "kdeconnect-app", "kdeconnect-cli", "kdeconnect-indicator")
        executables = {name: (root / "bin" / name).resolve(strict=True) for name in free_bins}
        for name, binary in executables.items():
            text = binary.read_text()
            self.assertNotIn("firejail", text.lower(), name)
            self.assertIn("-bwrap-exec", text, name)
            self.assertIn(config["bwrap"], text, name)

        self.assertEqual([Path(shlex.split(c)[0]).resolve(strict=True) for c in config["kdeconnectExecStart"]], [executables["kdeconnectd"]])
        for entry, *bins in (
            ("share/applications/firefox.desktop", "firefox"),
            ("share/applications/imv.desktop", "imv"),
            ("share/applications/mpv.desktop", "mpv"),
            ("share/applications/bitwarden.desktop", "bitwarden"),
            ("etc/xdg/autostart/org.kde.kdeconnect.daemon.desktop", "kdeconnectd"),
            ("share/dbus-1/services/org.kde.kdeconnect.service", "kdeconnectd"),
            ("share/applications/writer.desktop", "libreoffice"),
            ("share/applications/org.remmina.Remmina.desktop", "remmina", "remmina-file-wrapper"),
        ):
            exec_lines = [line[5:] for line in (root / entry).read_text().splitlines() if line.startswith("Exec=")]
            self.assertEqual({Path(shlex.split(line)[0]).resolve(strict=True) for line in exec_lines}, {executables[n] for n in bins})

        def record_args(wrapper_path, *extra_args, cwd=None, extra_env=None):
            _, _, argv = self.record(wrapper_path, *extra_args, cwd=cwd, env=self.env | (extra_env or {}))
            return Arguments(argv[:-2])

        nested_userns = {"firefox", "google-chrome", "google-chrome-stable", "bitwarden", "anytype"}
        for name in (*free_bins, "google-chrome", "google-chrome-stable", "anytype"):
            args = record_args((recorded_root / "bin" / name).resolve(strict=True))
            self.assertEqual(("--disable-userns",) in args.options, name not in nested_userns, name)

        # Firefox vs firefox-direct and Chrome vs google-chrome-direct profile isolation.
        ff_args = record_args(recorded_root / "bin/firefox", extra_env={"TZ": "Europe/London"})
        self.assertEqual(ff_args.env.get("TZ"), "Europe/London")
        ff_args.index("--bind", self.home / ".config/mozilla/firefox", self.home / ".config/mozilla/firefox")
        self.assertNotIn(("--bind", str(self.home / ".config/mozilla/firefox-direct"), str(self.home / ".config/mozilla/firefox-direct")), ff_args.options)
        ff_direct_backend = re.search(r"(/nix/store/[^\s\"']+/bin/firefox)\b", (recorded_root / "bin/firefox-direct").read_text()).group(1)
        ff_direct_args = record_args(ff_direct_backend, extra_env={"XDG_CACHE_HOME": str(self.home / ".cache/mozilla/firefox-direct")})
        ff_direct_args.index("--bind", self.home / ".config/mozilla/firefox-direct", self.home / ".config/mozilla/firefox-direct")
        self.assertNotIn(("--bind", str(self.home / ".config/mozilla/firefox"), str(self.home / ".config/mozilla/firefox")), ff_direct_args.options)

        for xwl_app in ("bitwarden", "anytype"):
            xwl_cmd = record_args(recorded_root / "bin" / xwl_app).command
            self.assertIn("--xwayland-init", xwl_cmd)
            self.assertIn("--ozone-platform=x11", xwl_cmd)

        # imv roFileArgsUnder single-file binds.
        if (self.home / ".gemini").is_symlink():
            (self.home / ".gemini").unlink()
        brain = self.home / ".gemini/antigravity-cli/brain/s1"
        brain.mkdir(mode=0o700, parents=True)
        shot, dash, secret, escape = brain / "shot.png", brain / "-dash.png", brain / "transcript.jsonl", brain / "escape.png"
        for f in (shot, dash, secret):
            f.write_text("data\n")
        escape.symlink_to(self.home / ".ssh/config")
        imv_args = record_args(recorded_root / "bin/imv", "shot.png", "--", "-dash.png", str(escape), cwd=brain)
        imv_args.index("--ro-bind", shot, shot)
        imv_args.index("--ro-bind", dash, dash)
        for forbidden in (self.home / ".gemini", brain, secret, escape, self.home / ".ssh/config"):
            self.assertNotIn(("--ro-bind", str(forbidden), str(forbidden)), imv_args.options)

        # wrapDesktop .desktop/autostart/.service rewriting & /etc/localtime -> /etc/zoneinfo symlink preservation.
        original, output = Path(config["fixture"]), Path(config["desktopPrimitives"]["desktopPackage"])
        self.assertIn(f'Exec="{output}/bin/sandbox-probe" --open %U', (output / "share/applications/probe.desktop").read_text())
        self.assertIn(f"Exec={output}/libexec/kdeconnectd --autostart", (output / "etc/xdg/autostart/probe.desktop").read_text())
        probe_args = record_args(output / "bin/sandbox-probe", "arg1")
        self.assertEqual(probe_args.command, [config["tini"], "-g", "--", f"{original}/bin/sandbox-probe", "two words", "arg1"])
        probe_args.index("--ro-bind", config["mesa"], config["mesa"])
        localtime = Path("/etc/localtime")
        if localtime.is_symlink() and "/zoneinfo/" in str(localtime.resolve()):
            zone_root, zone_rel = str(localtime.resolve()).rsplit("/zoneinfo/", 1)
            probe_args.index("--ro-bind", f"{zone_root}/zoneinfo", "/etc/zoneinfo")
            probe_args.index("--symlink", f"/etc/zoneinfo/{zone_rel}", "/etc/localtime")

    def test_wayland_security_context_with_headless_sway(self):
        wrapper = config["desktopPrimitives"]["wayland"]
        # 1. Headless environment skips cleanly.
        _, _, argv = self.record(wrapper, env={k: v for k, v in self.env.items() if k != "WAYLAND_DISPLAY"})
        headless_args = Arguments(argv[:-2])
        self.assertNotIn("WAYLAND_DISPLAY", headless_args.env)

        # 2. Real headless Sway + wayland-info proves wp_security_context_manager_v1 + privileged wlroots globals are filtered out!
        sway_env = self.env | {"WLR_BACKENDS": "headless", "WLR_RENDERER": "pixman", "LIBGL_ALWAYS_SOFTWARE": "1"}
        with subprocess.Popen([config["sway"], "-c", "/dev/null"], env=sway_env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as sway:
            try:
                deadline, host_sock, host_info = time.monotonic() + 10, None, ""
                while time.monotonic() < deadline and not host_info:
                    self.assertIsNone(sway.poll(), "headless sway exited unexpectedly")
                    host_sock = next((p for p in self.runtime.glob("wayland-*") if p.is_socket()), None)
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                        if host_sock and s.connect_ex(str(host_sock)) == 0:
                            res = subprocess.run([config["waylandInfo"]], env=self.env | {"WAYLAND_DISPLAY": host_sock.name}, capture_output=True, text=True, timeout=5)
                            host_info = res.stdout if res.returncode == 0 and "wp_security_context_manager_v1" in res.stdout else ""
                    select.select([], [], [], 0 if host_info else 0.02)
                self.assertTrue(host_info, "headless sway Wayland handshake did not become ready")
                restricted_globals = (
                    "wp_security_context_manager_v1",
                    "zwlr_screencopy_manager_v1",
                    "zwp_virtual_keyboard_manager_v1",
                    "zwlr_data_control_manager_v1",
                )
                self.assertIn("wl_shm", host_info)
                for g in restricted_globals:
                    self.assertIn(g, host_info)

                # Wrapper mounts masked XDG_RUNTIME_DIR with wayland-0 + pipewire-0 and cleans up bwrap-runtime.*
                _, _, wargv = self.record(wrapper, env=self.env | {"WAYLAND_DISPLAY": host_sock.name})
                wargs = Arguments(wargv[:-2])
                self.assertEqual(wargs.env["WAYLAND_DISPLAY"], "wayland-0")
                wl_bind, = [op for op in wargs.options if op[0] == "--ro-bind" and op[2] == str(self.runtime / "wayland-0")]
                self.assertNotEqual(wl_bind[1], str(host_sock))
                self.assertLess(wargs.index("--tmpfs", self.runtime), wargs.index(*wl_bind))
                wargs.index("--ro-bind", self.runtime / "pipewire-0", self.runtime / "pipewire-0")
                self.assertEqual(list(self.runtime.glob("bwrap-runtime.*")), [])

                # Live client through bwrap-exec security-context socket sees wl_shm, zero restricted globals, and no leaked close_fd.
                sec_dir = self.runtime / "secctx-live"
                sec_dir.mkdir(mode=0o700)
                sec_sock = sec_dir / "wayland-0"
                runner = self.home / "wl-client-runner"
                runner.write_text(
                    f"#!{sys.executable}\nimport json, os, subprocess, sys\n"
                    "os.close(int(sys.argv[sys.argv.index('--seccomp') + 1]))\n"
                    "fds = sorted(int(x) for x in os.listdir('/proc/self/fd'))\n"
                    f"info = subprocess.check_output([{str(config['waylandInfo'])!r}], env={{**os.environ, 'WAYLAND_DISPLAY': {str(sec_sock)!r}}}, text=True)\n"
                    "print(json.dumps({'fds': fds, 'info': info}))\n"
                )
                runner.chmod(0o700)
                client_raw = invoke(
                    [config["bwrapExec"], "--cleanup-dir", str(sec_dir), "--secctx-socket", str(sec_sock),
                     "--app-id", "org.example.Probe", "--instance-id", "inst-42", str(runner)],
                    env=self.env | {"WAYLAND_DISPLAY": host_sock.name}, text=True, timeout=10,
                )
                client = json.loads(client_raw)
                self.assertIn("wl_shm", client["info"])
                for g in restricted_globals:
                    self.assertNotIn(g, client["info"])
                # Only stdio (0,1,2), info_fd, and listdir's dirfd may exist (close_pipe[1] is O_CLOEXEC).
                self.assertLessEqual(len(client["fds"]), 5, client["fds"])
                self.assertFalse(sec_dir.exists())
            finally:
                sway.terminate()
                sway.wait(timeout=5)

    def test_dbus_proxy_filtering_and_teardown(self):
        wrapper = config["desktopPrimitives"]["dbus"]
        sandbox_mod = runpy.run_path(config["sandboxSource"])
        # 1. Unset or dead bus skips cleanly.
        stale = self.runtime / "stale-bus"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(stale))
        s.close()
        _, _, argv = self.record(wrapper, env=self.env | {"DBUS_SESSION_BUS_ADDRESS": f"unix:path={stale}"})
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", Arguments(argv[:-2]).env)

        # 2. Live dbus-daemon + xdg-dbus-proxy via bwrap-exec enforces rules and tears down on exit.
        host_bus = self.runtime / "bus"
        dbus_addr = f"unix:path={host_bus},guid=0123456789abcdef0123456789abcdef"
        with subprocess.Popen(
            [config["dbusDaemon"], "--config-file", config["sandboxDbusSessionConf"], "--address", f"unix:path={host_bus}", "--nofork"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as daemon:
            try:
                deadline, bus_ready = time.monotonic() + 10, False
                while time.monotonic() < deadline and not bus_ready:
                    self.assertIsNone(daemon.poll(), "dbus-daemon exited unexpectedly")
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                        bus_ready = host_bus.is_socket() and s.connect_ex(str(host_bus)) == 0 and subprocess.run(
                            [config["gdbus"], "call", "--session", "--dest", "org.freedesktop.DBus", "--object-path", "/org/freedesktop/DBus", "--method", "org.freedesktop.DBus.Peer.Ping"],
                            env=self.env | {"DBUS_SESSION_BUS_ADDRESS": dbus_addr}, capture_output=True, timeout=5).returncode == 0
                    select.select([], [], [], 0 if bus_ready else 0.02)
                self.assertTrue(bus_ready)

                _, _, dargv = self.record(wrapper, env=self.env | {"DBUS_SESSION_BUS_ADDRESS": dbus_addr})
                dargs = Arguments(dargv[:-2])
                self.assertEqual(dargs.env["DBUS_SESSION_BUS_ADDRESS"], f"unix:path={self.runtime / 'bus'}")
                self.assertEqual(list(self.runtime.glob("bwrap-runtime.*")), [])

                policy_file = next(Path(t) for t in shlex.split(Path(wrapper).read_text()) if t.endswith("-bwrap.json"))
                proxy_rules = sandbox_mod["dbus_proxy_args"](json.loads(policy_file.read_text())["dbus"])
                rt_dir = self.runtime / "dbus-live"
                rt_dir.mkdir(mode=0o700)
                proxy_sock = rt_dir / "bus"
                hold_runner = self.home / "dbus-hold"
                hold_runner.write_text(
                    f"#!{sys.executable}\nimport os, sys\n"
                    "os.close(int(sys.argv[sys.argv.index('--seccomp') + 1]))\n"
                    "print(','.join(os.listdir('/proc/self/fd')), flush=True)\nsys.stdin.readline()\n"
                )
                hold_runner.chmod(0o700)

                with subprocess.Popen(
                    [config["bwrapExec"], "--cleanup-dir", str(rt_dir), "--dbus-proxy", config["xdgDbusProxy"],
                     "--dbus-socket", str(proxy_sock), *(x for r in proxy_rules for x in ("--dbus-arg", r)), str(hold_runner)],
                    env=self.env | {"DBUS_SESSION_BUS_ADDRESS": dbus_addr},
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ) as sup:
                    try:
                        self.assertTrue(select.select([sup.stdout], [], [], 10)[0])
                        child_fds = [int(x) for x in sup.stdout.readline().strip().split(",") if x]
                        self.assertLessEqual(len(child_fds), 5, child_fds)
                        self.assertTrue(proxy_sock.is_socket())

                        proxy_pid = next(
                            int(p.name) for p in Path("/proc").iterdir() if p.name.isdigit()
                            and str(proxy_sock) in (p / "cmdline").read_bytes().decode(errors="ignore").split("\0")
                        )
                        cenv, gdbus = self.env | {"DBUS_SESSION_BUS_ADDRESS": f"unix:path={proxy_sock}"}, config["gdbus"]
                        req = lambda name: subprocess.run(  # noqa: E731
                            [gdbus, "call", "--session", "--dest", "org.freedesktop.DBus", "--object-path", "/org/freedesktop/DBus",
                             "--method", "org.freedesktop.DBus.RequestName", name, "0"],
                            env=cenv, capture_output=True, text=True, timeout=5,
                        )
                        self.assertEqual(req("org.example.Probe").returncode, 0)
                        self.assertIn("AccessDenied", req("org.fcitx.Fcitx5").stderr)
                        self.assertIn("ServiceUnknown", req("org.example.Forbidden").stderr)

                        ping = lambda obj: subprocess.run(  # noqa: E731
                            [gdbus, "call", "--session", "--dest", "org.freedesktop.portal.Desktop", "--object-path", obj,
                             "--method", "org.freedesktop.DBus.Peer.Ping"],
                            env=cenv, capture_output=True, text=True, timeout=5,
                        )
                        self.assertNotIn("AccessDenied", ping("/org/freedesktop/portal/desktop/request/1_2/tok").stderr)
                        self.assertIn("AccessDenied", ping("/org/freedesktop/portal/desktop/admin").stderr)

                        sup.stdin.write("done\n")
                        sup.stdin.flush()
                        self.assertEqual(sup.wait(timeout=10), 0)
                    finally:
                        if sup.poll() is None:
                            sup.kill()
                        sup.stdin.close()

                with self.assertRaises(ProcessLookupError):
                    os.kill(proxy_pid, 0)
                self.assertFalse(rt_dir.exists())
            finally:
                daemon.terminate()
                daemon.wait(timeout=5)

    def test_secret_environment_and_private_xwayland(self):
        # 1. Secret env via sealed bwrap --args memfd: absent from bwrap argv, omitted when unset.
        secret_wrapper = config["desktopPrimitives"]["secretEnv"]
        secret_bw, secret_multi = "bw-ultra-secret-999", "line1\nline2=val"
        _, _, sargv = self.record(secret_wrapper, env=self.env | {"BW_SESSION": secret_bw, "MULTI_LINE_SECRET": secret_multi})
        joined = "\0".join(sargv)
        self.assertNotIn(secret_bw, joined)
        self.assertNotIn("line1", joined)
        sargs = Arguments(sargv[:-2])
        self.assertNotIn("BW_SESSION", sargs.env)
        clearenv_idx = sargs.index("--clearenv")
        self.assertEqual(sargs.options[clearenv_idx + 1][0], "--args")

        clean_env = {k: v for k, v in self.env.items() if k not in {"BW_SESSION", "MULTI_LINE_SECRET"}}
        _, _, uargv = self.record(secret_wrapper, env=clean_env)
        self.assertFalse(any(op[0] == "--args" for op in Arguments(uargv[:-2]).options))

        # 2. Private XWayland: private 01777 /tmp, READY=1 handshake, no .Xauthority, clean satellite teardown.
        for key in ("xwayland", "xwaylandRwWork"):
            _, _, xargv = self.record(config["desktopPrimitives"][key], env=self.env | {"TMPDIR": "/tmp"})
            xargs = Arguments(xargv[:-2])
            for flag in ("--bind", "--ro-bind"):
                self.assertNotIn((flag, "/tmp", "/tmp"), xargs.options)
            tmp_idx = xargs.index("--tmpfs", "/tmp")
            self.assertEqual(xargs.options[tmp_idx - 1], ("--perms", "01777"))
            self.assertEqual(xargs.command[5:8], ["--xwayland-init", config["xwaylandSatellite"], config["immodulesCache"]])

        xwl_tmp, sat_rec = self.home / "private-tmp", self.home / "sat.json"
        xwl_tmp.mkdir(mode=0o700)
        self.enterContext(socket.socket(socket.AF_UNIX)).bind(str(self.runtime / "wayland-0"))
        mock_sat = self.home / "mock-satellite"
        mock_sat.write_text(
            f"#!{sys.executable}\nimport json, os, signal, socket, sys, time\nfrom pathlib import Path\n"
            f"Path({str(sat_rec)!r}).write_text(json.dumps({{'pid': os.getpid(), 'argv': sys.argv[1:], 'ts': time.monotonic()}}))\n"
            "s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM); s.sendto(b'READY=1\\n', os.environ['NOTIFY_SOCKET']); s.close()\n"
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\nwhile True: time.sleep(0.2)\n"
        )
        mock_sat.chmod(0o700)
        app_out = invoke(
            [sys.executable, config["sandboxSource"], "--xwayland-init", str(mock_sat), config["immodulesCache"], "--",
             sys.executable, "-c", "import json, os, time; print(json.dumps({'ts': time.monotonic(), 'DISPLAY': os.environ.get('DISPLAY'), "
             "'XAUTHORITY': os.environ.get('XAUTHORITY'), 'GTK_IM_MODULE': os.environ.get('GTK_IM_MODULE'), "
             "'GTK_IM_MODULE_FILE': os.environ.get('GTK_IM_MODULE_FILE'), 'WAYLAND_DISPLAY': os.environ.get('WAYLAND_DISPLAY'), "
             "'NIXOS_OZONE_WL': os.environ.get('NIXOS_OZONE_WL')}))"],
            cwd=self.repo, env=self.env | {"WAYLAND_DISPLAY": "wayland-0", "NIXOS_OZONE_WL": "1", "BWRAP_XWAYLAND_TMP": str(xwl_tmp)},
            text=True, timeout=10,
        )
        app_info, sat_info = json.loads(app_out), json.loads(sat_rec.read_text())
        self.assertEqual(sat_info["argv"], [":0", "-nolisten", "tcp", "-nolisten", "local", "-ac"])
        self.assertFalse((xwl_tmp / ".Xauthority").exists())
        self.assertEqual((xwl_tmp / ".X11-unix").stat().st_mode & 0o7777, 0o1777)
        self.assertGreaterEqual(app_info["ts"], sat_info["ts"])
        self.assertEqual(app_info["DISPLAY"], f"unix:{xwl_tmp / '.X11-unix/X0'}")
        self.assertIsNone(app_info["XAUTHORITY"])
        self.assertEqual(app_info["GTK_IM_MODULE"], "fcitx")
        self.assertIsNone(app_info["WAYLAND_DISPLAY"])
        self.assertIsNone(app_info["NIXOS_OZONE_WL"])
        with self.assertRaises(ProcessLookupError):
            os.kill(sat_info["pid"], 0)

    def test_live_namespaces(self):
        probe = subprocess.run(["unshare", "--user", "true"], env=os.environ | {"LC_ALL": "C"}, capture_output=True, text=True)
        if sys.argv[1:2] != ["--live-namespaces"] and probe.returncode == 1 and "Operation not permitted" in probe.stderr:
            self.skipTest(probe.stderr.strip())
        probe.check_returncode()

        # 1. Live seccomp enforcement inside bwrap: AF_PACKET -> EAFNOSUPPORT, ptrace/kexec_load -> EPERM, normal execution succeeds.
        seccomp_out = invoke(
            [config["real"]["seccomp"], "-c",
             "import ctypes, errno, json, socket\n"
             "libc = ctypes.CDLL(None, use_errno=True)\n"
             "try:\n    socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0)\n    pkt = 0\n"
             "except OSError as e:\n    pkt = e.errno\n"
             "libc.ptrace(0, 0, 0, 0); pt = ctypes.get_errno()\n"
             "libc.syscall(246, 0, 0, 0, 0); kx = ctypes.get_errno()\n"
             "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.close()\n"
             "print(json.dumps({'pkt': pkt, 'ptrace': pt, 'kexec': kx}))"],
            cwd=self.repo, env=self.env, text=True, timeout=20,
        )
        self.assertEqual(json.loads(seccomp_out), {"pkt": errno.EAFNOSUPPORT, "ptrace": errno.EPERM, "kexec": errno.EPERM})

        # 2. Live --secret-env via bwrap --args FD: injected into env, hidden from cmdline, FD closed before exec.
        secret_out = invoke(
            [config["real"]["secretLive"], "-c",
             "import json, os; print(json.dumps({'bw': os.environ.get('BW_SESSION'), 'fds': sorted(int(x) for x in os.listdir('/proc/self/fd'))}))"],
            cwd=self.repo, env=self.env | {"BW_SESSION": "live-sealed-secret"}, text=True, timeout=20,
        )
        secret_state = json.loads(secret_out)
        self.assertEqual(secret_state["bw"], "live-sealed-secret")
        self.assertLessEqual(len(secret_state["fds"]), 4, secret_state["fds"])

        # 3. Live mounts & masks across all 5 modes + roFileArgsUnder.
        common = (
            'set -eu; test "$LANG" = C.UTF-8; test -z "${BW_SESSION+x}"; test -r /etc/nsswitch.conf; '
            'test -x /bin/sh && test -x /bin/bash; test "$(id -u)" = "$(cut -d: -f3 /etc/passwd)"; '
            'hello >/dev/null; test "$(cat "$1")" = "fixture data"\n'
        )
        host = (
            'test "$(cat ordinary)" = fixture\n'
            'for path in "$HOME/.ssh" "$HOME/backups" .secrets tmp/vps; do test -z "$(ls -A -- "$path")"; if touch "$path/new" 2>/dev/null; then exit 1; fi; done\n'
            'for path in keys.txt project.key "$HOME/.pki" "$HOME/.gemini" "$HOME/.git-credentials"; do test -c "$path" && test ! -s "$path"; done\n'
            'if touch "$HOME/new" 2>/dev/null; then exit 1; fi; test -z "${SSH_AUTH_SOCK+x}"\n'
        )
        display, _ice, agent, _tmux, _kitty = self.ipc_sockets()
        host_user_ns, host_net_ns = os.readlink("/proc/self/ns/user"), os.readlink("/proc/self/ns/net")
        scripts = {
            "hermetic": 'test ! -e ordinary && test ! -e "$HOME/input" && test -z "${SSH_AUTH_SOCK+x}"',
            "ro-host": host + 'test -s "$SSL_CERT_FILE"\nif touch new 2>/dev/null; then exit 1; fi',
            "ro-full": (
                'for path in ordinary .secrets/data keys.txt project.key "$HOME/.ssh/config" "$HOME/backups/data" "$HOME/.git-credentials"; do test "$(cat "$path")" = fixture; done\n'
                'for socket in "$2" "$3" "$4"; do test ! -e "$socket"; done\n'
                'test "$(readlink /proc/self/ns/user)" != "$5" && test "$(readlink /proc/self/ns/net)" != "$6"\n'
                'test "$TMPDIR" = /run/bwrap-tmp && touch "$TMPDIR/private"\n'
                'for path in "$HOME" . .secrets /tmp; do if touch "$path/ro-full-write" 2>/dev/null; then exit 1; fi; done'
            ),
            "rw-work": host + 'touch new "$HOME/Downloads/new"\nif touch .git/injected 2>/dev/null; then exit 1; fi',
            "scoped": 'test "$(cat "$HOME/input")" = fixture && test "$(cat .secrets/granted)" = fixture && test ! -e .secrets/data && test -S "$XDG_RUNTIME_DIR/pipewire-0" && touch "$TMPDIR/new" "$HOME/state with spaces/new"',
        }
        for mode, script in scripts.items():
            extra = [display, agent, self.agent, host_user_ns, host_net_ns] if mode == "ro-full" else []
            invoke([config["real"][mode], "-c", common + script, "probe", config["storeFile"], *extra], cwd=self.repo, env=self.env, timeout=20)

        if (self.home / ".gemini").is_symlink():
            (self.home / ".gemini").unlink()
        live_brain = self.home / ".gemini/antigravity-cli/brain/live-1"
        live_brain.mkdir(mode=0o700, parents=True)
        live_shot, live_secret = live_brain / "shot.png", live_brain / "secret.json"
        live_shot.write_text("png-bytes\n")
        live_secret.write_text("top-secret\n")
        invoke(
            [config["real"]["roFileArgs"], "-c",
             'set -eu; test "$(cat "$1")" = png-bytes; test ! -e "$(dirname "$1")/secret.json"; test ! -e "$2"; if touch "$1" 2>/dev/null; then exit 1; fi',
             "probe", str(live_shot), str(self.home / ".ssh/config")],
            cwd=live_brain, env=self.env, timeout=20,
        )

        # 4. Signal forwarding (SIGTERM, killpg, SIGKILL, SIGWINCH) across hermetic, host-pid, and tool.
        trap_script = 'trap "echo caught-TERM; exit 0" TERM\necho "$$ $PPID $(readlink /proc/self/ns/pid)"\nread -r hold\nexit 99\n'
        for mode in ("hermetic", "host-pid", "tool"):
            for action in ("terminate", "killpg", "kill"):
                with subprocess.Popen(
                    [config["real"][mode], "-c", trap_script], cwd=self.repo, env=self.env,
                    start_new_session=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                ) as proc:
                    try:
                        self.assertTrue(select.select([proc.stdout], [], [], 10)[0])
                        _pid, parent, ns = proc.stdout.readline().split()
                        self.assertEqual(parent == "1", mode != "host-pid")
                        self.assertEqual(ns != os.readlink("/proc/self/ns/pid"), mode != "host-pid")
                        if action == "killpg":
                            os.killpg(proc.pid, signal.SIGTERM)
                        elif action == "terminate":
                            proc.terminate()
                        else:
                            proc.kill()
                        self.assertEqual(proc.wait(timeout=5), -signal.SIGKILL if action == "kill" else 0)
                        self.assertEqual(proc.stdout.readline(), "" if action == "kill" else "caught-TERM\n")
                    finally:
                        proc.kill()
                        proc.stdin.close()

        winch_script = 'trap "echo caught-WINCH; exit 0" WINCH\necho ready\nwhile true; do sleep 0.05; done\n'
        for mode in ("hermetic", "host-pid"):
            with subprocess.Popen([config["real"][mode], "-c", winch_script], cwd=self.repo, env=self.env, start_new_session=True, stdout=subprocess.PIPE, text=True) as proc:
                try:
                    self.assertTrue(select.select([proc.stdout], [], [], 10)[0])
                    self.assertEqual(proc.stdout.readline().strip(), "ready")
                    os.kill(proc.pid, signal.SIGWINCH)
                    self.assertEqual(proc.wait(timeout=5), 0)
                    self.assertEqual(proc.stdout.readline().strip(), "caught-WINCH")
                finally:
                    proc.kill()

        # 5. Live dev-tools execution.
        workflow = self.repo / ".github/workflows/ci.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("name: ci\non: push\njobs:\n  lint:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n")
        net_dir = self.repo / "tmp/devtools/network"
        net_dir.mkdir(parents=True)
        (net_dir / "config.json").write_text('{"log":{"level":"warn"}}\n')
        (self.repo / "sample.nix").write_text("{ }\n")
        invoke([config["realDevTools"]["actionlint"]], cwd=self.repo, env=self.env, timeout=20)
        invoke([config["realDevTools"]["singBox"], "check", "-c", "tmp/devtools/network/config.json"], cwd=self.repo, env=self.env, timeout=20)
        self.assertIn("oranc", invoke([config["realDevTools"]["oranc"], "--help"], cwd=self.repo, env=self.env, text=True, timeout=20).lower())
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
