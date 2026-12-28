"""Temporary share selection, container mounts, login policy and shutdown."""
import csv
import fcntl
import os
from pathlib import Path
import signal
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from tests.support import ROOT, load_script

httpserver = load_script("files/httpserver.py")


class ShareTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / "public, files"
        self.source.mkdir()
        login = self.root / "index.html"
        login.write_text("<script>const grouped = @GROUPED_CODE@;</script>")
        self.settings = dict(home=str(self.root), persistRoot="/persist", port=8444,
                             blockedNames=[".git", ".env.*"], blockedPaths=[],
                             loginPage=str(login), image="site-httpserver:test")


class SelectionTest(ShareTest):
    def test_rejects_source_links_before_resolution(self):
        file = self.source / "report.pdf"
        file.touch()
        link = self.root / "alias"
        for target in (file, self.source, self.root / "missing"):
            with self.subTest(target=target):
                link.symlink_to(target)
                with self.assertRaisesRegex(ValueError, "Symbolic link"):
                    httpserver.selection(link, self.settings)
                link.unlink()

    def test_rejects_nested_links_even_inside_blocked_directories(self):
        nested = self.source / "nested"
        nested.mkdir()
        (nested / ".git").mkdir()
        file = self.source / "file"
        file.touch()
        for parent, target in ((nested, file), (nested, self.source), (nested / ".git", nested / "missing")):
            with self.subTest(target=target):
                link = parent / "link"
                link.symlink_to(target)
                with self.assertRaisesRegex(ValueError, "Symbolic link"):
                    httpserver.selection(self.source, self.settings)
                link.unlink()

    def test_unreadable_subdirectory_fails_closed(self):
        private = self.source / "private"
        private.mkdir()
        scandir = os.scandir

        def scan(path):
            if Path(path) == private:
                raise PermissionError("unreadable")
            return scandir(path)

        with mock.patch.object(os, "scandir", scan), self.assertRaisesRegex(PermissionError, "unreadable"):
            httpserver.selection(self.source, self.settings)

    def test_read_only_masks_cover_paths_and_name_globs(self):
        (self.source / "nested/.git").mkdir(parents=True)
        (self.source / "nested/.env.local").write_text("private")
        (self.source / "nested/token, file").write_text("private")
        (self.source / "a, directory").mkdir()
        (self.source / "a, directory/child").write_text("private")
        backing = Path("/persist/downloads")
        self.settings["blockedPaths"] = [str(backing / name) for name in (
            "nested/token, file", "a, directory/child", "missing", "a, directory", "nested/token, file",
        )]
        entries = [(self.source, "dev", backing), (Path("/"), "dev", Path("/"))]
        with mock.patch.object(httpserver, "mounts", return_value=entries):
            source, denied = httpserver.selection(self.source, self.settings)
        args = httpserver.directory_mounts(source, denied, self.root)
        destinations = []
        masks = set()
        for flag, spec in zip(args[::2], args[1::2], strict=True):
            self.assertEqual(flag, "--mount")
            fields = next(csv.reader([spec]))
            self.assertIn("readonly", fields)
            self.assertIn("bind-recursive=disabled", fields)
            options = dict(field.split("=", 1) for field in fields if "=" in field)
            destination = options["destination"]
            destinations.append(destination)
            path = Path(options["source"])
            if destination == "/share":
                self.assertEqual(path, source)
                continue
            self.assertEqual(path.parent, self.root / "masks")
            self.assertNotIn(path, masks)
            masks.add(path)
            if destination in ("/share/a, directory", "/share/nested/.git"):
                self.assertEqual(list(path.iterdir()), [])
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o555)
            else:
                self.assertEqual(path.read_bytes(), b"")
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o444)
        self.assertEqual(destinations, [
            "/share", "/share/a, directory", "/share/nested/.env.local",
            "/share/nested/.git", "/share/nested/token, file",
        ])
        self.assertEqual((source / "nested/token, file").read_text(), "private")

    def test_dufs_hides_basenames_of_nested_paths(self):
        args = httpserver.dufs_arguments(self.settings, ["nested/token, file", "dir/secret.key"],
                                         self.source, "browse")
        hidden = args[args.index("--hidden") + 1].split(",")
        self.assertCountEqual(hidden, [".git", ".env.*", "token? file", "secret.key"])


class ConfigurationTest(ShareTest):
    def config(self, code):
        return httpserver.configuration(self.settings, ["nested/private"], self.source, code, "a" * 64, True)

    def test_protected_locations_check_session_before_disclosing_a_block(self):
        config = self.config("ABCD-1234-EFGH")
        self.assertIn("error_page 401 =200 @login;", config)
        rules = [line for line in config.splitlines() if "return 404;" in line]
        self.assertEqual(len(rules), 2)
        self.assertIn(".git", rules[0])
        self.assertIn("^/nested/private", rules[1])
        for rule in rules:
            self.assertIn("if ($share_authorized = 0) { return 401; } return 404;", rule)

    def test_open_share_keeps_cors_and_direct_blocks(self):
        config = self.config(None)
        self.assertNotIn("$share_authorized", config)
        self.assertNotIn("limit_req_zone", config)
        self.assertEqual(config.count("return 404;"), 2)
        self.assertIn('add_header Access-Control-Allow-Origin "*" always;', config)

    def test_login_limit_uses_haproxy_ipv4_address_or_ipv6_prefix(self):
        frontend = (ROOT / "modules/services/files.nix").read_text()
        backend = frontend.split("\n    backend temporary\n", 1)[1].split("'';", 1)[0]
        self.assertIn("http-request set-header X-Real-Client-Key %[src,ipmask(32,64)]", backend)
        config = self.config("ABCD-1234-EFGH")
        self.assertIn("map $http_x_real_client_key $login_limit_key", config)
        self.assertIn("default $http_x_real_client_key;", config)
        self.assertIn('"" $login_fallback;', config)
        self.assertIn("map $http_x_forwarded_for $login_fallback", config)
        self.assertIn("limit_req_zone $login_limit_key zone=login:1m rate=1r/s;", config)

    def test_device_authorization_precedes_body_buffering(self):
        frontend = (ROOT / "modules/services/files.nix").read_text().split("frontend https", 1)[1]
        wait = frontend.index("http-request wait-for-body")
        for acl in ("device_present", "device_verified", "device_allowed"):
            self.assertLess(frontend.index(f"http-request deny deny_status 403 if !temporary !{acl}"), wait)
        self.assertLess(wait, frontend.index("http-request set-var(txn.request_body)"))


class LifecycleTest(ShareTest):
    def setUp(self):
        super().setUp()
        self.runtime = self.root / "runtime"
        self.socket = self.runtime / "socket/backend.sock"
        self.socket.parent.mkdir(parents=True)
        self.enterContext(mock.patch.object(httpserver, "RUNTIME", self.runtime))
        self.run = self.enterContext(mock.patch.object(subprocess, "run"))
        self.run.return_value.returncode = 0
        self.start = self.enterContext(mock.patch.object(subprocess, "Popen"))
        self.process = self.start.return_value
        self.process.poll.return_value = None

    def share(self):
        httpserver.share(self.source, [], self.settings, None, False, None)

    def test_interrupt_during_spawn_and_again_during_removal(self):
        removed = []

        def spawn(command, **kwargs):
            self.socket.touch()
            signal.raise_signal(signal.SIGINT)
            return self.process

        def run(command, **kwargs):
            if command[1] == "rm":
                with (self.runtime / "lock").open() as lock, self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                signal.raise_signal(signal.SIGINT)
                self.assertTrue(self.socket.exists())
                self.assertGreater(kwargs["timeout"], 0)
                removed.append(command)
            return subprocess.CompletedProcess(command, 0)

        handler = signal.getsignal(signal.SIGINT)
        self.start.side_effect = spawn
        self.run.side_effect = run
        with self.assertRaises(KeyboardInterrupt):
            self.share()
        command = self.start.call_args.args[0]
        name = command[command.index("--name") + 1]
        self.assertRegex(name, r"^site-httpserver-[0-9a-f]{16}$")
        self.process.kill.assert_called_once()
        self.assertGreater(self.process.wait.call_args.kwargs["timeout"], 0)
        self.assertEqual(removed, [["docker", "rm", "--force", name]])
        self.assertFalse(self.socket.exists())
        self.assertEqual(signal.getsignal(signal.SIGINT), handler)
        self.assertEqual(list(self.runtime.glob("share-*")), [])

    def test_wait_timeout_still_removes_name_id_and_socket(self):
        import socket as socklib
        import threading

        cid = "b" * 64
        listener = socklib.socket(socklib.AF_UNIX)

        def serve_once():
            conn, _ = listener.accept()
            with conn:
                conn.recv(512)
                conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n")

        def spawn(command, **kwargs):
            Path(command[command.index("--cidfile") + 1]).write_text(cid)
            listener.bind(str(self.socket))
            listener.listen(1)
            threading.Thread(target=serve_once, daemon=True).start()
            return self.process

        self.addCleanup(listener.close)
        self.start.side_effect = spawn
        self.process.wait.side_effect = subprocess.TimeoutExpired("docker", 5)
        with mock.patch.object(httpserver, "describe_share", side_effect=KeyboardInterrupt) as describe:
            with self.assertRaises(subprocess.TimeoutExpired):
                self.share()
        describe.assert_called_once()
        command = self.start.call_args.args[0]
        name = command[command.index("--name") + 1]
        self.assertEqual(self.run.call_args.args[0], ["docker", "rm", "--force", name, cid])
        self.assertFalse(self.socket.exists())
