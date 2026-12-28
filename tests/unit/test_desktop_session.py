"""Unit tests for sandbox supervision, container helpers, and desktop session guards."""

import asyncio
import errno
import fcntl
import io
import json
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from tests.support import ROOT, load_script


sandbox = load_script("devtools/sandbox.py")
prune_caches = load_script("containers/prune_caches.py")
port_forward = load_script("containers/port_forward.py")
power = load_script("desktop/power.py")
health = load_script("desktop/health.py")


def _extract_options(argv):
    boundary = argv.index("--")
    bwrap_idx = next(i for i, tok in enumerate(argv[:boundary]) if Path(tok).name == "bwrap")
    options = []
    values = iter(argv[bwrap_idx + 1:boundary])
    pairs = {"--bind", "--ro-bind", "--dev-bind", "--symlink", "--setenv", "--ro-bind-data"}
    single = {"--cap-drop", "--tmpfs", "--proc", "--dev", "--dir", "--perms", "--remount-ro", "--chdir", "--info-fd", "--seccomp", "--args"}
    for flag in values:
        count = 2 if flag in pairs else int(flag in single)
        options.append((flag, *(next(values) for _ in range(count))))
    return options


class BwrapExecTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compiler = shutil.which("cc") or shutil.which("gcc")
        cls.scanner = shutil.which("wayland-scanner")
        cls.pkgconfig = shutil.which("pkg-config")
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="bwrap-exec-unit-")
        cls.binary = None
        if cls.compiler and cls.scanner and cls.pkgconfig:
            check = subprocess.run([cls.pkgconfig, "--exists", "wayland-client", "wayland-protocols", "libseccomp"])
            if check.returncode == 0:
                tmp = Path(cls._tmpdir.name)
                proto_dir = subprocess.check_output([cls.pkgconfig, "--variable=pkgdatadir", "wayland-protocols"], text=True).strip()
                xml = f"{proto_dir}/staging/security-context/security-context-v1.xml"
                hdr, code = tmp / "security-context-v1-client-protocol.h", tmp / "security-context-v1-protocol.c"
                subprocess.run([cls.scanner, "client-header", xml, str(hdr)], check=True)
                subprocess.run([cls.scanner, "private-code", xml, str(code)], check=True)
                flags = subprocess.check_output([cls.pkgconfig, "--cflags", "--libs", "wayland-client", "libseccomp"], text=True).split()
                cls.binary = tmp / "bwrap-exec"
                subprocess.run(
                    [cls.compiler, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{tmp}",
                     str(ROOT / "scripts/devtools/bwrap-exec.c"), str(code), *flags, "-o", str(cls.binary)],
                    check=True,
                )

    @classmethod
    def tearDownClass(cls):
        cls._tmpdir.cleanup()

    def test_sigwinch_forwarding_and_split_info_pipe(self):
        if not self.binary:
            self.skipTest("bwrap-exec build dependencies unavailable")
        with tempfile.TemporaryDirectory(prefix="bwrap-exec-run-") as tmp:
            fake_bwrap = Path(tmp) / "fake-bwrap"
            fake_bwrap.write_text(
                f"#!{sys.executable}\n"
                "import os, subprocess, sys, time\n"
                "info_fd = int(sys.argv[sys.argv.index('--info-fd') + 1])\n"
                "child = subprocess.Popen([sys.executable, '-c', r'''\n"
                "import os, signal, sys\n"
                "os.setsid()\n"
                "signals = {signal.SIGWINCH, signal.SIGTERM}\n"
                "signal.pthread_sigmask(signal.SIG_BLOCK, signals)\n"
                "os.write(1, b'READY\\n')\n"
                "while True:\n"
                "    sig = signal.sigwait(signals)\n"
                "    if sig == signal.SIGTERM:\n"
                "        os.write(1, b'TERM\\n')\n"
                "        sys.exit(0)\n"
                "    os.write(1, b'WINCH\\n')\n"
                "'''])\n"
                "payload = f'{{\"child-pid\": {child.pid}, \"padding\": \"' + ('x' * 2048) + '\"}}'\n"
                "for part in (payload[:15], payload[15:40], payload[40:]):\n"
                "    os.write(info_fd, part.encode()); time.sleep(0.02)\n"
                "os.close(info_fd); sys.exit(child.wait())\n"
            )
            fake_bwrap.chmod(0o700)
            with subprocess.Popen(
                [str(self.binary), str(fake_bwrap), "--", "true"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
            ) as proc:
                try:
                    self.assertTrue(select.select([proc.stdout], [], [], 5)[0])
                    self.assertEqual(proc.stdout.readline().strip(), "READY")
                    os.kill(proc.pid, signal.SIGWINCH)
                    self.assertTrue(select.select([proc.stdout], [], [], 5)[0])
                    self.assertEqual(proc.stdout.readline().strip(), "WINCH")
                    proc.terminate()
                    self.assertTrue(select.select([proc.stdout], [], [], 5)[0])
                    self.assertEqual(proc.stdout.readline().strip(), "TERM")
                    self.assertEqual(proc.wait(timeout=5), 0)
                finally:
                    proc.kill()

    def test_exited_child_in_info_pipe_does_not_hang(self):
        if not self.binary:
            self.skipTest("bwrap-exec build dependencies unavailable")
        with tempfile.TemporaryDirectory(prefix="bwrap-exec-esrch-") as tmp:
            fake_bwrap = Path(tmp) / "fake-bwrap"
            fake_bwrap.write_text(
                f"#!{sys.executable}\n"
                "import os, subprocess, sys\n"
                "info_fd = int(sys.argv[sys.argv.index('--info-fd') + 1])\n"
                "child = subprocess.Popen([sys.executable, '-c', 'pass'])\n"
                "child.wait()\n"
                "os.write(info_fd, f'{{\"child-pid\": {child.pid}}}\\n'.encode())\n"
                "os.close(info_fd); sys.exit(7)\n"
            )
            fake_bwrap.chmod(0o700)
            result = subprocess.run([str(self.binary), str(fake_bwrap), "--", "true"], capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 7, result.stderr)

    def test_cleanup_dir_secret_args_and_seccomp_bpf(self):
        if not self.binary:
            self.skipTest("bwrap-exec build dependencies unavailable")
        with tempfile.TemporaryDirectory(prefix="bwrap-exec-ext-") as tmp:
            tmp_path = Path(tmp)
            cleanup_dir = tmp_path / "cleanup"
            (cleanup_dir / "nested").mkdir(parents=True, mode=0o700)
            (cleanup_dir / "nested/wayland-0").write_text("sock")

            fake_bwrap = tmp_path / "fake-bwrap"
            fake_bwrap.write_text(
                f"#!{sys.executable}\n"
                "import ctypes, errno, fcntl, json, os, socket, struct, sys\n"
                "args_idx = sys.argv.index('--args')\n"
                "sec_fd = int(sys.argv[sys.argv.index('--seccomp') + 1])\n"
                "args_fd = int(sys.argv[args_idx + 1])\n"
                "seals = fcntl.fcntl(args_fd, fcntl.F_GET_SEALS)\n"
                "secret_raw = os.read(args_fd, 4096).decode()\n"
                "bpf = os.read(sec_fd, 65536)\n"
                "libc = ctypes.CDLL(None, use_errno=True)\n"
                "class SockFprog(ctypes.Structure):\n"
                "    _fields_ = [('len', ctypes.c_ushort), ('filter', ctypes.c_char_p)]\n"
                "libc.prctl(38, 1, 0, 0, 0)\n"
                "prog = SockFprog(len(bpf) // 8, ctypes.c_char_p(bpf))\n"
                "rc_sec = libc.prctl(22, 2, ctypes.byref(prog), 0, 0)\n"
                "pkt_err = 0\n"
                "try:\n"
                "    socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0)\n"
                "except OSError as e:\n"
                "    pkt_err = e.errno\n"
                "libc.ptrace(0, 0, 0, 0)\n"
                "ptrace_err = ctypes.get_errno()\n"
                "print(json.dumps({'after_clearenv': sys.argv[args_idx - 1] == '--clearenv',\n"
                "    'env_bw': os.environ.get('BW_SESSION'), 'seals': seals,\n"
                "    'tokens': secret_raw.split('\\0'), 'rc_sec': rc_sec,\n"
                "    'pkt_err': pkt_err, 'ptrace_err': ptrace_err}))\n"
            )
            fake_bwrap.chmod(0o700)

            result = subprocess.run(
                [str(self.binary), "--cleanup-dir", str(cleanup_dir), "--secret-env", "BW_SESSION",
                 str(fake_bwrap), "--clearenv", "--", "true"],
                env=os.environ | {"BW_SESSION": "unit-secret-val"},
                capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(cleanup_dir.exists())
            out = json.loads(result.stdout)
            req = fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SEAL
            self.assertTrue(out["after_clearenv"])
            self.assertIsNone(out["env_bw"])
            self.assertEqual(out["seals"] & req, req)
            self.assertEqual(out["tokens"], ["--setenv", "BW_SESSION", "unit-secret-val", ""])
            self.assertEqual(out["rc_sec"], 0)
            self.assertEqual(out["pkt_err"], errno.EAFNOSUPPORT)
            self.assertEqual(out["ptrace_err"], errno.EPERM)


class SandboxPolicyAndSupervisionTests(unittest.TestCase):
    def _run_sandbox_recording(self, policy_overrides, *, cwd, in_repo=False):
        with tempfile.TemporaryDirectory(prefix="sandbox-unit-") as tmp:
            tmp_path = Path(tmp)
            fake_git = tmp_path / "git"
            fake_git.write_text(f"#!/bin/sh\n{'echo ' + str(cwd) if in_repo else 'exit 128'}\n")
            fake_git.chmod(0o700)
            fake_tmpfiles = tmp_path / "systemd-tmpfiles"
            fake_tmpfiles.write_text("#!/bin/sh\ncat >/dev/null\nexit 0\n")
            fake_tmpfiles.chmod(0o700)
            for name in ("closure", "ca.crt", "nsswitch.conf"):
                (tmp_path / name).write_text("")
            policy = {
                "kind": "tool", "name": "probe", "network": False, "project": False,
                "writable": [], "nix": False, "extraWritablePaths": [], "roCwdWritableSubdirs": [],
                "roCwdMarkers": [], "roPaths": [], "rwPaths": [], "maskedRelPaths": [],
                "forwardSshAgent": False, "passEnvironment": [], "extraEnvironment": {},
                "command": "/bin/true", "path": "/bin", "closure": str(tmp_path / "closure"),
                "terminfo": "/terminfo", "shell": "/bin/sh", "init": "/bin/tini",
                "ca": str(tmp_path / "ca.crt"), "nsswitch": str(tmp_path / "nsswitch.conf"),
                "git": str(fake_git), "tmpfiles": str(fake_tmpfiles), **policy_overrides,
            }
            policy_path = tmp_path / "policy.json"
            policy_path.write_text(json.dumps(policy))
            captured = {}
            old_cwd = Path.cwd()
            os.chdir(cwd)
            try:
                with (
                    mock.patch.object(sys, "argv", ["sandbox.py", str(policy_path), "/bin/bwrap-exec", "/bin/bwrap"]),
                    mock.patch.object(sandbox, "exec_supervisor", side_effect=lambda argv: captured.setdefault("args", list(argv))),
                ):
                    sandbox.main()
            finally:
                os.chdir(old_cwd)
            return _extract_options(captured["args"])

    def test_project_false_masks_adhoc_cwd_secrets(self):
        with tempfile.TemporaryDirectory(prefix="adhoc-cwd-") as tmp:
            cwd = Path(tmp).resolve()
            for dirname in (".secrets", ".codex", ".wrangler", ".config", "tmp"):
                (cwd / dirname).mkdir()
                (cwd / dirname / "secret").write_text("data\n")
            (cwd / ".secrets/granted").write_text("ok\n")
            (cwd / "keys.txt").write_text("secret\n")
            (cwd / "deploy.key").write_text("secret\n")

            options = self._run_sandbox_recording({"project": False, "roPaths": ["$CWD", "$CWD/.secrets/granted"]}, cwd=cwd, in_repo=False)
            cwd_bind = options.index(("--ro-bind", str(cwd), str(cwd)))
            for dirname in (".secrets", ".codex", ".wrangler", ".config", "tmp"):
                target = str(cwd / dirname)
                mask_idx = options.index(("--tmpfs", target))
                self.assertLess(cwd_bind, mask_idx)
                self.assertLess(mask_idx, options.index(("--remount-ro", target)))
            for filename in ("keys.txt", "deploy.key"):
                self.assertLess(cwd_bind, options.index(("--ro-bind", "/dev/null", str(cwd / filename))))
            granted = str(cwd / ".secrets/granted")
            self.assertLess(options.index(("--tmpfs", str(cwd / ".secrets"))), options.index(("--ro-bind", granted, granted)))

    def test_project_false_in_repo_preserves_cache_and_logs_mounts(self):
        with tempfile.TemporaryDirectory(prefix="repo-cwd-") as tmp:
            cwd = Path(tmp).resolve()
            (cwd / ".secrets").mkdir()
            (cwd / "keys.txt").write_text("secret\n")
            options = self._run_sandbox_recording({"project": False, "roPaths": ["$CWD"]}, cwd=cwd, in_repo=True)
            tmp_mask = options.index(("--tmpfs", str(cwd / "tmp")))
            cache = str(cwd / "tmp/.cache/nixos-config-tools/probe/cache")
            logs = str(cwd / "tmp/.cache/nixos-config-tools/probe/logs")
            self.assertLess(tmp_mask, max(i for i, op in enumerate(options) if op == ("--bind", cache, cache)))
            self.assertLess(tmp_mask, max(i for i, op in enumerate(options) if op == ("--bind", logs, logs)))

    def test_project_false_guards_slash_tmp_cwd(self):
        options = self._run_sandbox_recording({"project": False}, cwd=Path("/tmp"), in_repo=False)
        self.assertNotIn(("--tmpfs", "/tmp/tmp"), options)
        self.assertNotIn(("--tmpfs", "/tmp/.secrets"), options)


class PruneCachesTests(unittest.TestCase):
    LAYOUT = json.dumps(
        {
            "version": 1,
            "mounts": [{"id": "cargo", "target": "/home/vscode/.cargo", "mode": "0700"}],
        }
    )

    def test_caches_in_use_ignores_vanished_container(self):
        def fake_run(cmd, **_kwargs):
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout=json.dumps([{"Mounts": [{"Source": "/cache/cargo"}]}]),
                stderr="Error: No such object: dead123\n",
            )

        with (
            mock.patch.object(prune_caches.subprocess, "check_output", return_value="dead123\nlive456\n"),
            mock.patch.object(prune_caches.subprocess, "run", side_effect=fake_run),
        ):
            self.assertTrue(prune_caches.caches_in_use({"/cache"}))

        def fake_run_all_vanished(cmd, **_kwargs):
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="[]\n",
                stderr="Error: No such object: dead123\n",
            )

        with (
            mock.patch.object(prune_caches.subprocess, "check_output", return_value="dead123\n"),
            mock.patch.object(prune_caches.subprocess, "run", side_effect=fake_run_all_vanished),
        ):
            self.assertFalse(prune_caches.caches_in_use({"/cache"}))

        def fake_run_daemon_error(cmd, **_kwargs):
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="",
                stderr="Cannot connect to the Docker daemon\n",
            )

        with (
            mock.patch.object(prune_caches.subprocess, "check_output", return_value="live456\n"),
            mock.patch.object(prune_caches.subprocess, "run", side_effect=fake_run_daemon_error),
        ):
            with self.assertRaises(RuntimeError):
                prune_caches.caches_in_use({"/cache"})

    def test_dry_run_mounts_caches_read_only(self):
        with tempfile.TemporaryDirectory(prefix="prune-dry-") as tmp:
            cache_root = Path(tmp) / "cache"
            (cache_root / "cargo").mkdir(parents=True)
            commands = []

            def fake_run(cmd, **_kwargs):
                commands.append(cmd)
                return subprocess.CompletedProcess(cmd, 0)

            with (
                mock.patch.object(
                    prune_caches,
                    "inspect_image_layout",
                    return_value=(True, "sha256:img", self.LAYOUT),
                ),
                mock.patch.object(prune_caches, "caches_in_use", return_value=False),
                mock.patch.object(prune_caches.subprocess, "run", side_effect=fake_run),
            ):
                rc = prune_caches.main(["--cache-root", str(cache_root), "--", "--dry-run"])

            self.assertEqual(rc, 0)
            self.assertEqual(len(commands), 1)
            command = commands[0]
            image = command.index("sha256:img")
            options = command[:image]
            self.assertIn(f"{cache_root / 'cargo'}:/home/vscode/.cargo:ro", options)
            self.assertEqual(options[options.index("--entrypoint") + 1], "/usr/bin/devcontainer-runtime")
            self.assertEqual(command[image + 1:], ["prune-caches", "--idle", "--dry-run"])

    def test_advisory_lock_coordinates_idle_prune_and_devc(self):
        with tempfile.TemporaryDirectory(prefix="prune-lock-") as tmp:
            cache_root = Path(tmp) / "cache"
            cache_root.mkdir(mode=0o700)

            lock_blocked_during_run = []

            def check_lock_held(cmd, **_kwargs):
                probe = os.open(cache_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    try:
                        fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        lock_blocked_during_run.append(False)
                    except BlockingIOError:
                        lock_blocked_during_run.append(True)
                finally:
                    os.close(probe)
                return subprocess.CompletedProcess(cmd, 0)

            with (
                mock.patch.object(prune_caches, "inspect_image_layout", return_value=(True, "sha256:img", self.LAYOUT)),
                mock.patch.object(prune_caches, "caches_in_use", return_value=False),
                mock.patch.object(prune_caches.subprocess, "run", side_effect=check_lock_held),
            ):
                rc = prune_caches.main(["--cache-root", str(cache_root)])
            self.assertEqual(rc, 0)
            self.assertEqual(lock_blocked_during_run, [True])

            devc_fd = os.open(cache_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            self.addCleanup(os.close, devc_fd)
            fcntl.flock(devc_fd, fcntl.LOCK_SH)
            commands = []

            def record_cmd(cmd, **_kwargs):
                commands.append(cmd)
                return subprocess.CompletedProcess(cmd, 0)

            with (
                mock.patch.object(prune_caches, "inspect_image_layout", return_value=(True, "sha256:img", self.LAYOUT)),
                mock.patch.object(prune_caches, "caches_in_use", return_value=False),
                mock.patch.object(prune_caches.subprocess, "run", side_effect=record_cmd),
            ):
                rc_active = prune_caches.main(["--cache-root", str(cache_root)])
                stderr_buf = io.StringIO()
                with mock.patch.object(sys, "stderr", stderr_buf):
                    rc_explicit = prune_caches.main(["--cache-root", str(cache_root), "--", "--idle"])

            self.assertEqual(rc_active, 0)
            self.assertNotIn("--idle", commands[0])
            self.assertEqual(rc_explicit, 1)
            self.assertIn("refusing --idle", stderr_buf.getvalue())

            fcntl.flock(devc_fd, fcntl.LOCK_UN)
            lock_free_during_non_idle = []

            def check_lock_released(cmd, **_kwargs):
                probe = os.open(cache_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    lock_free_during_non_idle.append(True)
                except BlockingIOError:
                    lock_free_during_non_idle.append(False)
                finally:
                    os.close(probe)
                self.assertNotIn("--idle", cmd)
                return subprocess.CompletedProcess(cmd, 0)

            with (
                mock.patch.object(prune_caches, "inspect_image_layout", return_value=(True, "sha256:img", self.LAYOUT)),
                mock.patch.object(prune_caches, "caches_in_use", return_value=True),
                mock.patch.object(prune_caches.subprocess, "run", side_effect=check_lock_released),
            ):
                rc_busy = prune_caches.main(["--cache-root", str(cache_root)])
            self.assertEqual(rc_busy, 0)
            self.assertEqual(lock_free_during_non_idle, [True])


class PortForwardTests(unittest.TestCase):
    def test_helper_image_unchanged(self):
        self.assertEqual(port_forward.HELPER_IMAGE, "alpine/socat")

    def test_shutdown_cancels_active_connection_and_removes_stuck_helper(self):
        async def scenario():
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]

            exec_started = asyncio.Event()
            exec_terminated = []
            removed_helpers = []

            class FakeStdin:
                def __init__(self):
                    self.closed = False

                def write(self, _data):
                    pass

                async def drain(self):
                    pass

                def close(self):
                    self.closed = True

            class FakeStdout:
                def __init__(self, initial=b""):
                    self._initial = initial
                    self._block = asyncio.Event()

                async def readline(self):
                    if self._initial:
                        out, self._initial = self._initial, b""
                        return out
                    await self._block.wait()
                    return b""

                async def read(self, _n):
                    await self._block.wait()
                    return b""

                def release(self):
                    self._block.set()

            class FakeProc:
                def __init__(self, *, initial_stdout=b"", ignore_stdin_eof=False):
                    self.stdin = FakeStdin()
                    self.stdout = FakeStdout(initial_stdout)
                    self.returncode = None
                    self._done = asyncio.Event()
                    self._ignore_stdin_eof = ignore_stdin_eof

                def terminate(self):
                    exec_terminated.append(self)
                    if not self._ignore_stdin_eof:
                        self.returncode = -signal.SIGTERM
                        self.stdout.release()
                        self._done.set()

                def kill(self):
                    self.returncode = -signal.SIGKILL
                    self.stdout.release()
                    self._done.set()

                async def wait(self):
                    await self._done.wait()
                    return self.returncode

            async def fake_exec(*args, **_kwargs):
                if args[:2] == ("docker", "run"):
                    cid_file = Path(args[args.index("--cidfile") + 1])
                    cid_file.write_text("helper-cid-9999\n", encoding="utf-8")
                    return FakeProc(initial_stdout=b"READY\n", ignore_stdin_eof=True)
                if args[:2] == ("docker", "exec"):
                    exec_started.set()
                    return FakeProc()
                if args[:3] == ("docker", "rm", "-f"):
                    removed_helpers.append(args[3])
                    done_proc = FakeProc()
                    done_proc.returncode = 0
                    done_proc._done.set()
                    return done_proc
                raise AssertionError(f"unexpected command: {args!r}")

            stop_event = asyncio.Event()
            cid = "a" * 64
            with mock.patch.object(port_forward.asyncio, "create_subprocess_exec", side_effect=fake_exec):
                serve_task = asyncio.create_task(
                    port_forward.serve_forwards(
                        [("target", cid, "127.0.0.1", port, "127.0.0.1", 8080)],
                        {cid: False},
                        stop_event=stop_event,
                        helper_wait_timeout=0.05,
                    )
                )
                for _ in range(50):
                    try:
                        reader, writer = await asyncio.open_connection("127.0.0.1", port)
                        break
                    except OSError:
                        await asyncio.sleep(0.02)
                else:
                    self.fail("port_forward server did not start listening")
                try:
                    await asyncio.wait_for(exec_started.wait(), timeout=2.0)
                    stop_event.set()
                    rc = await asyncio.wait_for(serve_task, timeout=3.0)
                    self.assertEqual(rc, 0)
                    eof = await asyncio.wait_for(reader.read(16), timeout=2.0)
                    self.assertEqual(eof, b"")
                finally:
                    writer.close()
                    await writer.wait_closed()

            self.assertTrue(exec_terminated)
            self.assertEqual(removed_helpers, ["helper-cid-9999"])

        asyncio.run(scenario())

    def test_clean_helper_exit_skips_force_remove(self):
        async def scenario():
            removed = []

            class CleanStdin:
                def __init__(self, on_close):
                    self._on_close = on_close

                def close(self):
                    self._on_close()

            class CleanProc:
                def __init__(self):
                    self.returncode = None
                    self._done = asyncio.Event()
                    self.stdin = CleanStdin(self._finish)

                def _finish(self):
                    self.returncode = 0
                    self._done.set()

                async def wait(self):
                    await self._done.wait()
                    return self.returncode

            with mock.patch.object(
                port_forward,
                "_force_remove_container",
                side_effect=lambda cid, **_kwargs: removed.append(cid),
            ):
                await port_forward._cleanup_helper("helper-clean-1", CleanProc(), wait_timeout=1.0)
            self.assertEqual(removed, [])

        asyncio.run(scenario())


class DesktopPowerTests(unittest.TestCase):
    def test_process_blockers_unwraps_bwrap_supervisors_and_ignores_user_double_dash(self):
        uid = os.getuid()
        other_uid = uid + 1
        store = "/nix/store/0123456789abcdfghijklmnpqrsvwxyz"
        procs = {
            "101": (
                uid, "S",
                [f"{store}-bwrap-exec", "--allow-userns", "--cleanup-dir", "/run/user/1000/bwrap-runtime.abc",
                 "--dbus-arg", "--filter", f"{store}-bubblewrap/bin/bwrap", "--info-fd", "5", "--seccomp", "6",
                 "--unshare-all", "--setenv", "TERM", "--", "--", f"{store}-tini/bin/tini", "-g", "--",
                 f"{store}-firefox/bin/.firefox-wrapped", "--no-remote", "--", "google-chrome"],
            ),
            "102": (
                uid, "S",
                [f"{store}-bwrap-exec", "--allow-userns", f"{store}-bubblewrap/bin/bwrap", "--unshare-all", "--",
                 f"{store}-tini/bin/tini", "-g", "--", f"{store}-python3/bin/python3", f"{store}-sandbox.py",
                 "--xwayland-init", f"{store}-xwayland-satellite/bin/xwayland-satellite", f"{store}-immodules.cache",
                 "--", f"{store}-bitwarden/bin/bitwarden", "--ozone-platform=x11"],
            ),
            "103": (
                uid, "S",
                [f"{store}-bubblewrap/bin/bwrap", "--unshare-all", "--args", "5", "--",
                 f"{store}-tini/bin/tini", "-g", "--", f"{store}-electron/bin/electron",
                 f"{store}-bitwarden/opt/Bitwarden/resources/app.asar"],
            ),
            "104": (
                uid, "S",
                [f"{store}-bubblewrap/bin/bwrap", "--unshare-all", "--",
                 f"{store}-tini/bin/tini", "-g", "--", f"{store}-imv/bin/imv", "--", "firefox"],
            ),
            "105": (other_uid, "S", [f"{store}-qemu/bin/qemu-system-x86_64", "-machine", "none"]),
        }
        with tempfile.TemporaryDirectory(prefix="proc-power-") as tmp:
            proc_root = Path(tmp)
            for pid, (proc_uid, state, argv) in procs.items():
                pdir = proc_root / pid
                pdir.mkdir()
                (pdir / "status").write_text(f"State:\t{state}\nUid:\t{proc_uid}\t{proc_uid}\t{proc_uid}\t{proc_uid}\n")
                (pdir / "cmdline").write_bytes(("\0".join(argv) + "\0").encode())
            with mock.patch.object(power.os, "readlink", side_effect=PermissionError("sandboxed")):
                logout_blockers = power.process_blockers(False, proc_root=proc_root)
                reboot_blockers = power.process_blockers(True, proc_root=proc_root)

        self.assertEqual(logout_blockers, ["Bitwarden: 2 process(es), PID 102, 103", "Firefox: 1 process(es), PID 101"])
        self.assertEqual(reboot_blockers, ["Bitwarden: 2 process(es), PID 102, 103", "Firefox: 1 process(es), PID 101", "QEMU: 1 process(es), PID 105"])

    def test_perform_logout_clears_session_sockets_before_swaymsg_exit(self):
        args = types.SimpleNamespace(
            rofi="/bin/rofi", systemctl="/bin/systemctl", swaymsg="/bin/swaymsg",
            dbus_update_activation_environment="/bin/dbus-update-activation-environment",
        )
        calls = []
        with (
            mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "sway:X-Sway", "SWAYSOCK": "/run/user/1000/sway-ipc.42.sock", "WAYLAND_DISPLAY": "wayland-1"}, clear=False),
            mock.patch.object(power.subprocess, "run", side_effect=lambda cmd, **_kw: (calls.append(list(cmd)), subprocess.CompletedProcess(cmd, 0, "", ""))[1]),
        ):
            power.perform_logout(args)
        self.assertEqual(calls, [
            ["/bin/systemctl", "--user", "unset-environment", "WAYLAND_DISPLAY", "SWAYSOCK", "DISPLAY"],
            ["/bin/dbus-update-activation-environment", "WAYLAND_DISPLAY=", "SWAYSOCK=", "DISPLAY="],
            ["/bin/swaymsg", "-s", "/run/user/1000/sway-ipc.42.sock", "exit"],
        ])

        calls.clear()
        with (
            mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "unsupported"}, clear=False),
            mock.patch.object(power.subprocess, "run", side_effect=lambda cmd, **_kw: calls.append(list(cmd))),
        ):
            with self.assertRaises(RuntimeError):
                power.perform_logout(args)
        self.assertEqual(calls, [])

    def test_devc_blockers_formatting_and_failure_tolerance(self):
        with mock.patch.object(power.subprocess, "run", return_value=subprocess.CompletedProcess(["docker"], 0, "nixos-config-AAAA1111\napp-BBBB2222\n", "")):
            self.assertEqual(power.devc_blockers(docker="/usr/bin/docker"), ["devc: 2 container(s), app-BBBB2222, nixos-config-AAAA1111"])
        many = "\n".join(f"ws-{i}" for i in range(7)) + "\n"
        with mock.patch.object(power.subprocess, "run", return_value=subprocess.CompletedProcess(["docker"], 0, many, "")):
            self.assertEqual(power.devc_blockers(docker="/usr/bin/docker"), ["devc: 7 container(s), ws-0, ws-1, ws-2, ws-3, ws-4, ws-5, …"])
        with mock.patch.object(power.subprocess, "run", return_value=subprocess.CompletedProcess(["docker"], 1, "", "daemon stopped")):
            self.assertEqual(power.devc_blockers(docker="/usr/bin/docker"), [])
        with mock.patch.object(power.subprocess, "run", side_effect=OSError("missing")):
            self.assertEqual(power.devc_blockers(docker="/usr/bin/docker"), [])

    def test_show_blockers_includes_devc_for_all_session_actions(self):
        args = types.SimpleNamespace(rofi="rofi", systemctl="systemctl", swaymsg="swaymsg")
        for action, system_action in (("Log out", False), ("Reboot", True), ("Power off", True)):
            messages = []
            with (
                mock.patch.object(power, "process_blockers", return_value=[]),
                mock.patch.object(power, "backup_blockers", return_value=[]),
                mock.patch.object(power, "devc_blockers", return_value=["devc: 1 container(s), repo-1234ABCD"]),
                mock.patch.object(power, "message", side_effect=lambda _r, text, out=messages: out.append(text)),
            ):
                self.assertTrue(power.show_blockers(args, action, system_action))
            self.assertIn(f"{action} is waiting for:", messages[0])
            self.assertIn("devc: 1 container(s), repo-1234ABCD", messages[0])


class DesktopHealthTests(unittest.TestCase):
    def _run_health(self, runtime_dir, power_dir, backup_file, notify_results, *, check_backup=False):
        notifications = []
        results = iter(notify_results)

        def fake_run(cmd, **_kwargs):
            if cmd[0] == "notify-send":
                notifications.append(cmd)
                outcome = next(results)
                if isinstance(outcome, Exception):
                    raise outcome
                return subprocess.CompletedProcess(cmd, outcome, stdout="", stderr="")
            if cmd[0] == "systemctl":
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            raise AssertionError(f"unexpected command: {cmd!r}")

        argv = ["--check-backup"] if check_backup else []
        with (
            mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(runtime_dir)}),
            mock.patch.object(health, "POWER_SUPPLY_DIR", power_dir),
            mock.patch.object(health, "BACKUP_STATUS_FILE", backup_file),
            mock.patch.object(health.subprocess, "run", side_effect=fake_run),
        ):
            rc = health.main(argv)
        self.assertEqual(rc, 0)
        state = json.loads((runtime_dir / "desktop-health.json").read_text())
        return notifications, state

    def test_battery_alert_retries_until_notify_send_succeeds(self):
        with tempfile.TemporaryDirectory(prefix="health-bat-") as tmp:
            root = Path(tmp)
            runtime_dir = root / "runtime"
            runtime_dir.mkdir()
            bat = root / "power/BAT0"
            bat.mkdir(parents=True)
            (bat / "type").write_text("Battery\n")
            (bat / "status").write_text("Discharging\n")
            (bat / "capacity").write_text("55\n")
            backup_file = root / "backup.json"

            sent, state = self._run_health(runtime_dir, root / "power", backup_file, [1])
            self.assertEqual(len(sent), 1)
            self.assertNotIn("battery", state)

            sent, state = self._run_health(runtime_dir, root / "power", backup_file, [0])
            self.assertEqual(len(sent), 1)
            self.assertEqual(state["battery"], "warning")

            sent, state = self._run_health(runtime_dir, root / "power", backup_file, [])
            self.assertEqual(sent, [])
            self.assertEqual(state["battery"], "warning")

            (bat / "capacity").write_text("45\n")
            sent, state = self._run_health(runtime_dir, root / "power", backup_file, [OSError("missing")])
            self.assertEqual(len(sent), 1)
            self.assertEqual(state["battery"], "warning")

            sent, state = self._run_health(runtime_dir, root / "power", backup_file, [0])
            self.assertEqual(len(sent), 1)
            self.assertEqual(state["battery"], "critical")

    def test_backup_alert_retries_until_notify_send_succeeds(self):
        with tempfile.TemporaryDirectory(prefix="health-backup-") as tmp:
            root = Path(tmp)
            runtime_dir = root / "runtime"
            runtime_dir.mkdir()
            power_dir = root / "power"
            power_dir.mkdir()
            backup_file = root / "status.json"
            failed_status = {
                "generated": time.time(),
                "repositories": {
                    "primary": {
                        "backup": {"state": "failed"},
                        "check": {"state": "ok"},
                        "canaryRestore": {"state": "ok"},
                        "maintenance": {"state": "ok"},
                    }
                },
            }
            backup_file.write_text(json.dumps(failed_status))

            sent, state = self._run_health(runtime_dir, power_dir, backup_file, [1], check_backup=True)
            self.assertEqual(len(sent), 1)
            self.assertNotIn("backup", state)

            sent, state = self._run_health(runtime_dir, power_dir, backup_file, [0], check_backup=True)
            self.assertEqual(len(sent), 1)
            self.assertEqual(state["backup"], ["primary：备份失败"])

            sent, state = self._run_health(runtime_dir, power_dir, backup_file, [], check_backup=True)
            self.assertEqual(sent, [])
            self.assertEqual(state["backup"], ["primary：备份失败"])

            failed_status["repositories"]["primary"]["backup"]["state"] = "ok"
            backup_file.write_text(json.dumps(failed_status))
            sent, state = self._run_health(runtime_dir, power_dir, backup_file, [], check_backup=True)
            self.assertEqual(sent, [])
            self.assertEqual(state["backup"], [])


if __name__ == "__main__":
    unittest.main()
