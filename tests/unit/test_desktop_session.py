"""Unit tests for sandbox supervision, container helpers, and desktop session guards."""

import asyncio
from contextlib import ExitStack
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
    options = []
    values = iter(argv[1:boundary])
    pairs = {"--bind", "--ro-bind", "--dev-bind", "--symlink", "--setenv", "--ro-bind-data"}
    single = {
        "--cap-drop",
        "--tmpfs",
        "--proc",
        "--dev",
        "--dir",
        "--perms",
        "--remount-ro",
        "--chdir",
        "--info-fd",
    }
    for flag in values:
        count = 2 if flag in pairs else int(flag in single)
        options.append((flag, *(next(values) for _ in range(count))))
    return options


class BwrapExecTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compiler = shutil.which("gcc")
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="bwrap-exec-unit-")
        cls.binary = Path(cls._tmpdir.name) / "bwrap-exec"
        if cls.compiler:
            subprocess.run(
                [
                    cls.compiler,
                    "-std=c11",
                    "-O2",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    str(ROOT / "scripts/devtools/bwrap-exec.c"),
                    "-o",
                    str(cls.binary),
                ],
                check=True,
            )

    @classmethod
    def tearDownClass(cls):
        cls._tmpdir.cleanup()

    def test_sigwinch_forwarding_and_split_info_pipe(self):
        if not self.compiler:
            self.skipTest("gcc unavailable")
        with tempfile.TemporaryDirectory(prefix="bwrap-exec-run-") as tmp:
            fake_bwrap = Path(tmp) / "fake-bwrap"
            fake_bwrap.write_text(
                f"#!{sys.executable}\n"
                "import os, signal, subprocess, sys, time\n"
                "info_fd = int(sys.argv[sys.argv.index('--info-fd') + 1])\n"
                "child = subprocess.Popen(\n"
                "    [sys.executable, '-c',\n"
                "     'import os, signal, sys, time\\n'\n"
                "     'os.setsid()\\n'\n"
                "     'got = []\\n'\n"
                "     'signal.signal(signal.SIGWINCH, lambda s, f: (got.append(s), print(\"WINCH\", flush=True)))\\n'\n"
                "     'signal.signal(signal.SIGTERM, lambda s, f: (print(\"TERM\", flush=True), sys.exit(0)))\\n'\n"
                "     'print(\"READY\", flush=True)\\n'\n"
                "     'while True: time.sleep(0.02)\\n'],\n"
                ")\n"
                "payload = f'{{\"child-pid\": {child.pid}, \"padding\": \"' + ('x' * 2048) + '\"}}'\n"
                "os.write(info_fd, payload[:15].encode())\n"
                "time.sleep(0.02)\n"
                "os.write(info_fd, payload[15:40].encode())\n"
                "time.sleep(0.02)\n"
                "os.write(info_fd, payload[40:].encode())\n"
                "os.close(info_fd)\n"
                "sys.exit(child.wait())\n"
            )
            fake_bwrap.chmod(0o700)
            with subprocess.Popen(
                [str(self.binary), str(fake_bwrap), "--", "true"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            ) as proc:
                try:
                    self.assertTrue(select.select([proc.stdout], [], [], 5)[0])
                    self.assertEqual(proc.stdout.readline().strip(), "READY")
                    time.sleep(0.05)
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
        if not self.compiler:
            self.skipTest("gcc unavailable")
        with tempfile.TemporaryDirectory(prefix="bwrap-exec-esrch-") as tmp:
            fake_bwrap = Path(tmp) / "fake-bwrap"
            fake_bwrap.write_text(
                f"#!{sys.executable}\n"
                "import os, subprocess, sys\n"
                "info_fd = int(sys.argv[sys.argv.index('--info-fd') + 1])\n"
                "child = subprocess.Popen([sys.executable, '-c', 'pass'])\n"
                "child.wait()\n"
                "os.write(info_fd, f'{{\"child-pid\": {child.pid}}}\\n'.encode())\n"
                "os.close(info_fd)\n"
                "sys.exit(7)\n"
            )
            fake_bwrap.chmod(0o700)
            result = subprocess.run(
                [str(self.binary), str(fake_bwrap), "--", "true"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(result.returncode, 7, result.stderr)

    def test_supervisor_hold_fd_cleanup_dir_and_secret_env(self):
        if not self.compiler:
            self.skipTest("gcc unavailable")
        with tempfile.TemporaryDirectory(prefix="bwrap-exec-ext-") as tmp:
            tmp_path = Path(tmp)
            trampoline = tmp_path / "bwrap-secret-env"
            subprocess.run(
                [
                    self.compiler,
                    "-std=c11",
                    "-O2",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    str(ROOT / "scripts/devtools/bwrap-secret-env.c"),
                    "-o",
                    str(trampoline),
                ],
                check=True,
            )
            cleanup_dir = tmp_path / "cleanup"
            cleanup_dir.mkdir(mode=0o700)
            (cleanup_dir / "wayland-0").write_text("sock")

            r_fd, w_fd = os.pipe()
            self.addCleanup(lambda: os.close(r_fd))

            fake_bwrap = tmp_path / "fake-bwrap"
            fake_bwrap.write_text(
                f"#!{sys.executable}\n"
                "import os, sys\n"
                "info_fd = int(sys.argv[sys.argv.index('--info-fd') + 1])\n"
                "os.write(info_fd, f'{{\"child-pid\": {os.getpid()}}}\\n'.encode())\n"
                "os.close(info_fd)\n"
                "sep = sys.argv.index('--')\n"
                "cmd = sys.argv[sep + 1:]\n"
                "os.execv(cmd[0], cmd)\n"
            )
            fake_bwrap.chmod(0o700)

            env = os.environ | {"BW_SESSION": "unit-secret-val"}
            result = subprocess.run(
                [
                    str(self.binary),
                    "--cleanup-dir",
                    str(cleanup_dir),
                    "--hold-fd",
                    str(w_fd),
                    "--secret-trampoline",
                    str(trampoline),
                    "--secret-env",
                    "BW_SESSION",
                    str(fake_bwrap),
                    "--",
                    sys.executable,
                    "-c",
                    f"import json, os; print(json.dumps({{'bw': os.environ.get('BW_SESSION'), 'has_hold_fd': {w_fd} in [int(x) for x in os.listdir('/proc/self/fd')]}}))",
                ],
                pass_fds=(w_fd,),
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            os.close(w_fd)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {"bw": "unit-secret-val", "has_hold_fd": False})
            self.assertFalse(cleanup_dir.exists())
            self.assertEqual(os.read(r_fd, 1), b"")


class SandboxPolicyAndSupervisionTests(unittest.TestCase):
    def _run_sandbox_recording(self, policy_overrides, *, cwd, in_repo=False):
        with tempfile.TemporaryDirectory(prefix="sandbox-unit-") as tmp:
            tmp_path = Path(tmp)
            fake_git = tmp_path / "git"
            fake_git.write_text(
                f"#!/bin/sh\n{'echo ' + str(cwd) if in_repo else 'exit 128'}\n"
            )
            fake_git.chmod(0o700)
            fake_tmpfiles = tmp_path / "systemd-tmpfiles"
            fake_tmpfiles.write_text("#!/bin/sh\ncat >/dev/null\nexit 0\n")
            fake_tmpfiles.chmod(0o700)
            closure = tmp_path / "closure"
            closure.write_text("")
            ca = tmp_path / "ca.crt"
            ca.write_text("")
            nsswitch = tmp_path / "nsswitch.conf"
            nsswitch.write_text("")
            policy = {
                "name": "probe",
                "network": False,
                "project": False,
                "writable": [],
                "nix": False,
                "extraWritablePaths": [],
                "roCwdWritableSubdirs": [],
                "roCwdMarkers": [],
                "roPaths": [],
                "rwPaths": [],
                "maskedRelPaths": [],
                "forwardSshAgent": False,
                "passEnvironment": [],
                "extraEnvironment": {},
                "command": "/bin/true",
                "path": "/bin",
                "closure": str(closure),
                "terminfo": "/terminfo",
                "shell": "/bin/sh",
                "init": "/bin/tini",
                "ca": str(ca),
                "nsswitch": str(nsswitch),
                "bwrap": "/bin/bwrap",
                "git": str(fake_git),
                "tmpfiles": str(fake_tmpfiles),
            }
            policy.update(policy_overrides)
            policy_path = tmp_path / "policy.json"
            policy_path.write_text(json.dumps(policy))

            captured = {}

            def fake_run_supervised(args, info_read, info_write, _stack, **_kwargs):
                os.close(info_read)
                os.close(info_write)
                captured["args"] = list(args)
                return 0

            old_cwd = Path.cwd()
            os.chdir(cwd)
            try:
                with (
                    mock.patch.object(sys, "argv", ["sandbox.py", str(policy_path)]),
                    mock.patch.object(sandbox, "run_supervised", side_effect=fake_run_supervised),
                ):
                    rc = sandbox.main()
            finally:
                os.chdir(old_cwd)
            self.assertEqual(rc, 0)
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

            options = self._run_sandbox_recording(
                {"project": False, "roPaths": ["$CWD", "$CWD/.secrets/granted"]},
                cwd=cwd,
                in_repo=False,
            )
            cwd_bind = options.index(("--ro-bind", str(cwd), str(cwd)))
            for dirname in (".secrets", ".codex", ".wrangler", ".config", "tmp"):
                target = str(cwd / dirname)
                mask_idx = options.index(("--tmpfs", target))
                self.assertLess(cwd_bind, mask_idx)
                self.assertLess(mask_idx, options.index(("--remount-ro", target)))
            for filename in ("keys.txt", "deploy.key"):
                self.assertLess(cwd_bind, options.index(("--ro-bind", "/dev/null", str(cwd / filename))))
            granted = str(cwd / ".secrets/granted")
            self.assertLess(
                options.index(("--tmpfs", str(cwd / ".secrets"))),
                options.index(("--ro-bind", granted, granted)),
            )

    def test_project_false_in_repo_preserves_cache_and_logs_mounts(self):
        with tempfile.TemporaryDirectory(prefix="repo-cwd-") as tmp:
            cwd = Path(tmp).resolve()
            (cwd / ".secrets").mkdir()
            (cwd / "keys.txt").write_text("secret\n")

            options = self._run_sandbox_recording(
                {"project": False, "roPaths": ["$CWD"]},
                cwd=cwd,
                in_repo=True,
            )
            tmp_mask = options.index(("--tmpfs", str(cwd / "tmp")))
            cache = str(cwd / "tmp/.cache/nixos-config-tools/probe/cache")
            logs = str(cwd / "tmp/.cache/nixos-config-tools/probe/logs")
            cache_bind = max(i for i, op in enumerate(options) if op == ("--bind", cache, cache))
            logs_bind = max(i for i, op in enumerate(options) if op == ("--bind", logs, logs))
            self.assertLess(tmp_mask, cache_bind)
            self.assertLess(tmp_mask, logs_bind)

    def test_project_false_guards_slash_tmp_cwd(self):
        options = self._run_sandbox_recording({"project": False}, cwd=Path("/tmp"), in_repo=False)
        self.assertNotIn(("--tmpfs", "/tmp/tmp"), options)
        self.assertNotIn(("--tmpfs", "/tmp/.secrets"), options)

    def _exercise_sigkill_escalation(self, *, lookup_error_on_kill):
        info_read, info_write = os.pipe()
        now = [100.0]
        sent_signals = []
        killed = []

        class FakeProcess:
            pid = 4242

            def __init__(self):
                self.returncode = None
                self._wait_calls = 0

            def poll(self):
                return self.returncode

            def kill(self):
                killed.append(True)
                self.returncode = -signal.SIGKILL

            def wait(self, timeout=None):
                self._wait_calls += 1
                if self._wait_calls == 1:
                    signal.raise_signal(signal.SIGTERM)
                elif self._wait_calls == 2:
                    now[0] += 30.0
                if self.returncode is None:
                    raise subprocess.TimeoutExpired(["bwrap"], timeout or 0)
                return self.returncode

        def fake_popen(_args, pass_fds=(), **_kwargs):
            os.write(pass_fds[0], b'{"child-pid": 5151}\n')
            return FakeProcess()

        fake_pidfd_r, fake_pidfd_w = os.pipe()
        os.close(fake_pidfd_w)

        def fake_pidfd_send_signal(fd, sig):
            sent_signals.append((fd, sig))
            if lookup_error_on_kill and sig == signal.SIGKILL:
                raise ProcessLookupError

        orig_read_bytes = Path.read_bytes

        def fake_read_bytes(self_path):
            if str(self_path) == "/proc/5151/status":
                return b"Name:\ttini\nPPid:\t4242\n"
            return orig_read_bytes(self_path)

        with (
            ExitStack() as stack,
            mock.patch.object(sandbox.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(sandbox.os, "pidfd_open", return_value=fake_pidfd_r),
            mock.patch.object(sandbox.signal, "pidfd_send_signal", side_effect=fake_pidfd_send_signal),
            mock.patch.object(sandbox, "pid1_ready", return_value=True),
            mock.patch.object(sandbox.time, "monotonic", side_effect=lambda: now[0]),
            mock.patch.object(Path, "read_bytes", fake_read_bytes),
        ):
            rc = sandbox.run_supervised(["bwrap"], info_read, info_write, stack)

        self.assertEqual(rc, 128 + signal.SIGKILL)
        self.assertEqual(sent_signals, [(fake_pidfd_r, signal.SIGTERM), (fake_pidfd_r, signal.SIGKILL)])
        self.assertEqual(killed, [True])

    def test_sigkill_escalation_after_stop_timeout(self):
        saved_handlers = {
            sig: signal.getsignal(sig)
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT)
        }
        self.addCleanup(
            lambda: [signal.signal(sig, handler) for sig, handler in saved_handlers.items()]
        )
        for lookup_error_on_kill in (False, True):
            with self.subTest(lookup_error_on_kill=lookup_error_on_kill):
                self._exercise_sigkill_escalation(lookup_error_on_kill=lookup_error_on_kill)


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

            # 1. Idle prune holds LOCK_EX across docker run.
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
                mock.patch.object(
                    prune_caches,
                    "inspect_image_layout",
                    return_value=(True, "sha256:img", self.LAYOUT),
                ),
                mock.patch.object(prune_caches, "caches_in_use", return_value=False),
                mock.patch.object(prune_caches.subprocess, "run", side_effect=check_lock_held),
            ):
                rc = prune_caches.main(["--cache-root", str(cache_root)])
            self.assertEqual(rc, 0)
            self.assertEqual(lock_blocked_during_run, [True])

            # 2. Shared lock held by devc disables --idle and refuses explicit --idle.
            devc_fd = os.open(cache_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            self.addCleanup(os.close, devc_fd)
            fcntl.flock(devc_fd, fcntl.LOCK_SH)
            commands = []

            def record_cmd(cmd, **_kwargs):
                commands.append(cmd)
                return subprocess.CompletedProcess(cmd, 0)

            with (
                mock.patch.object(
                    prune_caches,
                    "inspect_image_layout",
                    return_value=(True, "sha256:img", self.LAYOUT),
                ),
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

            # 3. Non-idle prune triggered by another container releases LOCK_EX before docker run.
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
                mock.patch.object(
                    prune_caches,
                    "inspect_image_layout",
                    return_value=(True, "sha256:img", self.LAYOUT),
                ),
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
                uid,
                "S",
                [
                    f"{store}-bwrap-dbus-launch",
                    "--handoff",
                    "--proxy",
                    f"{store}-xdg-dbus-proxy/bin/xdg-dbus-proxy",
                    "--",
                    f"{store}-wayland-secctx-launch",
                    "--handoff",
                    "--",
                    f"{store}-bwrap-exec",
                    "--cleanup-dir",
                    "/run/user/1000/bwrap-runtime.abc",
                    f"{store}-bubblewrap/bin/bwrap",
                    "--unshare-all",
                    "--setenv",
                    "TERM",
                    "--",
                    "--",
                    f"{store}-tini/bin/tini",
                    "-g",
                    "--",
                    f"{store}-firefox/bin/.firefox-wrapped",
                    "--no-remote",
                    "--",
                    "google-chrome",
                ],
            ),
            "102": (
                uid,
                "S",
                [
                    f"{store}-bwrap-exec",
                    f"{store}-bubblewrap/bin/bwrap",
                    "--unshare-all",
                    "--",
                    f"{store}-tini/bin/tini",
                    "-g",
                    "--",
                    f"{store}-bwrap-xwayland-init",
                    "--satellite",
                    f"{store}-xwayland-satellite/bin/xwayland-satellite",
                    "--immodules-cache",
                    f"{store}-immodules.cache",
                    "--",
                    f"{store}-bitwarden/bin/bitwarden",
                    "--ozone-platform=x11",
                ],
            ),
            "103": (
                uid,
                "S",
                [
                    f"{store}-bubblewrap/bin/bwrap",
                    "--unshare-all",
                    "--",
                    f"{store}-bwrap-secret-env",
                    "5",
                    "--",
                    f"{store}-tini/bin/tini",
                    "-g",
                    "--",
                    f"{store}-electron/bin/electron",
                    f"{store}-bitwarden/opt/Bitwarden/resources/app.asar",
                ],
            ),
            "104": (
                uid,
                "S",
                [
                    f"{store}-bubblewrap/bin/bwrap",
                    "--unshare-all",
                    "--",
                    f"{store}-tini/bin/tini",
                    "-g",
                    "--",
                    f"{store}-imv/bin/imv",
                    "--",
                    "firefox",
                ],
            ),
            "105": (
                other_uid,
                "S",
                [f"{store}-qemu/bin/qemu-system-x86_64", "-machine", "none"],
            ),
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

        self.assertEqual(
            logout_blockers,
            [
                "Bitwarden: 2 process(es), PID 102, 103",
                "Firefox: 1 process(es), PID 101",
            ],
        )
        self.assertEqual(
            reboot_blockers,
            [
                "Bitwarden: 2 process(es), PID 102, 103",
                "Firefox: 1 process(es), PID 101",
                "QEMU: 1 process(es), PID 105",
            ],
        )

    def test_perform_logout_clears_session_sockets_before_swaymsg_exit(self):
        args = types.SimpleNamespace(
            rofi="/bin/rofi",
            systemctl="/bin/systemctl",
            swaymsg="/bin/swaymsg",
            dbus_update_activation_environment="/bin/dbus-update-activation-environment",
        )
        calls = []

        def record_run(cmd, **_kwargs):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with (
            mock.patch.dict(
                os.environ,
                {
                    "XDG_CURRENT_DESKTOP": "sway:X-Sway",
                    "SWAYSOCK": "/run/user/1000/sway-ipc.42.sock",
                    "WAYLAND_DISPLAY": "wayland-1",
                },
                clear=False,
            ),
            mock.patch.object(power.subprocess, "run", side_effect=record_run),
        ):
            power.perform_logout(args)

        self.assertEqual(
            calls,
            [
                ["/bin/systemctl", "--user", "unset-environment", "WAYLAND_DISPLAY", "SWAYSOCK", "DISPLAY"],
                ["/bin/dbus-update-activation-environment", "WAYLAND_DISPLAY=", "SWAYSOCK=", "DISPLAY="],
                ["/bin/swaymsg", "-s", "/run/user/1000/sway-ipc.42.sock", "exit"],
            ],
        )

        # Unsupported desktop rejects before mutating activation environment.
        calls.clear()
        with (
            mock.patch.dict(os.environ, {"XDG_CURRENT_DESKTOP": "unsupported"}, clear=False),
            mock.patch.object(power.subprocess, "run", side_effect=record_run),
        ):
            with self.assertRaises(RuntimeError):
                power.perform_logout(args)
        self.assertEqual(calls, [])

    def test_devc_blockers_formatting_and_failure_tolerance(self):
        with mock.patch.object(
            power.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                ["docker"], 0, stdout="nixos-config-AAAA1111\napp-BBBB2222\n", stderr=""
            ),
        ):
            self.assertEqual(
                power.devc_blockers(docker="/usr/bin/docker"),
                ["devc: 2 container(s), app-BBBB2222, nixos-config-AAAA1111"],
            )

        many = "\n".join(f"ws-{i}" for i in range(7)) + "\n"
        with mock.patch.object(
            power.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["docker"], 0, stdout=many, stderr=""),
        ):
            self.assertEqual(
                power.devc_blockers(docker="/usr/bin/docker"),
                ["devc: 7 container(s), ws-0, ws-1, ws-2, ws-3, ws-4, ws-5, …"],
            )

        with mock.patch.object(
            power.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["docker"], 1, stdout="", stderr="daemon stopped"),
        ):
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
                mock.patch.object(
                    power,
                    "message",
                    side_effect=lambda _rofi, text, out=messages: out.append(text),
                ),
            ):
                blocked = power.show_blockers(args, action, system_action)
            self.assertTrue(blocked)
            self.assertEqual(len(messages), 1)
            self.assertIn(f"{action} is waiting for:", messages[0])
            self.assertIn("devc: 1 container(s), repo-1234ABCD", messages[0])

        messages = []
        with (
            mock.patch.object(power, "process_blockers", return_value=["QEMU: 1 process(es), PID 100"]),
            mock.patch.object(power, "backup_blockers", return_value=[]),
            mock.patch.object(power, "devc_blockers", return_value=[]),
            mock.patch.object(power, "message", side_effect=lambda _rofi, text: messages.append(text)),
        ):
            self.assertTrue(power.show_blockers(args, "Reboot", True))
        self.assertEqual(
            messages[0],
            "Reboot is waiting for:\n\nQEMU: 1 process(es), PID 100\n\n"
            "Close these applications or wait for the tasks, then try again.",
        )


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

            # First failure leaves battery unacknowledged.
            sent, state = self._run_health(runtime_dir, root / "power", backup_file, [1])
            self.assertEqual(len(sent), 1)
            self.assertNotIn("battery", state)

            # Retry succeeds and acknowledges warning.
            sent, state = self._run_health(runtime_dir, root / "power", backup_file, [0])
            self.assertEqual(len(sent), 1)
            self.assertEqual(state["battery"], "warning")

            # Steady warning does not re-notify.
            sent, state = self._run_health(runtime_dir, root / "power", backup_file, [])
            self.assertEqual(sent, [])
            self.assertEqual(state["battery"], "warning")

            # Escalation to critical fails -> preserves previous warning state.
            (bat / "capacity").write_text("45\n")
            sent, state = self._run_health(runtime_dir, root / "power", backup_file, [OSError("missing")])
            self.assertEqual(len(sent), 1)
            self.assertEqual(state["battery"], "warning")

            # Retry critical succeeds -> updates to critical.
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

            # First notify failure preserves unacknowledged backup state.
            sent, state = self._run_health(runtime_dir, power_dir, backup_file, [1], check_backup=True)
            self.assertEqual(len(sent), 1)
            self.assertNotIn("backup", state)

            # Next check retries and acknowledges on success.
            sent, state = self._run_health(runtime_dir, power_dir, backup_file, [0], check_backup=True)
            self.assertEqual(len(sent), 1)
            self.assertEqual(state["backup"], ["primary：备份失败"])

            # Steady failure does not repeat notification.
            sent, state = self._run_health(runtime_dir, power_dir, backup_file, [], check_backup=True)
            self.assertEqual(sent, [])
            self.assertEqual(state["backup"], ["primary：备份失败"])

            # Recovery clears acknowledged failure without sending a notification.
            failed_status["repositories"]["primary"]["backup"]["state"] = "ok"
            backup_file.write_text(json.dumps(failed_status))
            sent, state = self._run_health(runtime_dir, power_dir, backup_file, [], check_backup=True)
            self.assertEqual(sent, [])
            self.assertEqual(state["backup"], [])


if __name__ == "__main__":
    unittest.main()
