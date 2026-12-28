"""Exercise independent Restic repositories through backup, failure and restore."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import suppress
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from tests.support import ROOT, load_script
from tests.upgrade import checks

backup = load_script("backup/runner.py")
health = load_script("backup/health.py")


class RestBackend:
    """Expose a synthetic repository over Restic REST with observable reads and locks."""
    def __init__(self, repository):
        self.data_reads = 0
        self.vanish_on_lock = None
        self.reading = threading.Event()
        self.release = threading.Event()
        self.release.set()
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def serve(self):
                name = unquote(urlsplit(self.path).path).strip("/")
                path = repository / name
                if name.startswith("data/") and len(path.name) == 64:
                    path = path.parent / path.name[:2] / path.name
                body, content_type = b"", "application/octet-stream"
                if self.command == "GET" and name.startswith("data/"):
                    fixture.data_reads += 1
                if self.command == "POST":
                    if name.startswith("locks/") and fixture.vanish_on_lock is not None:
                        fixture.vanish_on_lock.unlink()
                        fixture.vanish_on_lock = None
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(self.rfile.read(int(self.headers["Content-Length"])))
                elif not path.exists():
                    return self.send_error(404)
                elif self.command == "DELETE":
                    path.unlink()
                elif path.is_dir():
                    # Local repositories shard data packs; REST lists them flat.
                    body = json.dumps([{"name": p.name, "size": p.stat().st_size}
                                       for p in path.rglob("*") if p.is_file()]).encode()
                    content_type = "application/vnd.x.restic.rest.v2"
                else:
                    if name.startswith("data/") and not fixture.release.is_set():
                        fixture.reading.set()
                        fixture.release.wait(30)
                    body = path.read_bytes()
                code = 200
                if self.headers.get("Range"):
                    start, end = self.headers["Range"].removeprefix("bytes=").split("-")
                    body = body[int(start):int(end) + 1 if end else None]
                    code = 206
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    with suppress(BrokenPipeError, ConnectionResetError):
                        self.wfile.write(body)

            do_GET = do_HEAD = do_POST = do_DELETE = serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"rest:http://127.0.0.1:{self.server.server_port}/"

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def pause_reads(self):
        self.reading.clear()
        self.release.clear()


class RepositoryTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repository = self.root / "repository"
        self.source = self.root / "source"
        self.source.mkdir()
        self.state = self.root / "site-backup-limited"
        self.path = self.root / "policy.json"
        self.success = self.state / "backup-success.json"
        self.enterContext(patch.dict(os.environ, RESTIC_REPOSITORY=str(self.repository),
                                     RESTIC_PASSWORD="synthetic", RESTIC_CACHE_DIR=str(self.root / "cache")))
        os.environ.pop("RESTIC_REPOSITORY_FILE", None)
        os.environ.pop("RESTIC_PASSWORD_FILE", None)
        subprocess.run(["restic", "init"], check=True, capture_output=True)

    def remote(self):
        backend = RestBackend(self.repository)
        self.addCleanup(backend.close)
        os.environ["RESTIC_REPOSITORY"] = backend.url
        return backend

    def restore(self):
        destination = self.root / ("restored-" + self.state.name)
        subprocess.run(["restic", "restore", "latest", "--target", destination, "--verify"], check=True, capture_output=True)
        return destination


class ScheduledBackupTest(RepositoryTest):
    def setUp(self):
        super().setUp()
        (self.source / "canary").write_text("recoverable")
        self.policy = {
            "host": "fixture", "roots": [{"path": "canary", "required": True}],
            "canary": {"path": "canary", "sha256": backup.hashlib.sha256(b"recoverable").hexdigest()},
            "retention": ["--keep-last", "1"], "checkPartitions": 2,
            "minimumIntervalSeconds": {"check": 7 * 86400, "restore-test": 7 * 86400, "maintenance": 30 * 86400},
            "automatic": {"retryIntervalSeconds": {"maintenance": 0}},
            "schedule": {"timeZone": "Asia/Shanghai", "windows": [
                {"start": "10:10", "end": "12:00", "maintenance": False},
                {"start": "21:10", "end": "23:00", "maintenance": True}]},
        }
        self.now = datetime.fromisoformat("2027-03-15T13:30:00+00:00").timestamp()
        self.enterContext(patch.object(backup.time, "time", side_effect=lambda: self.now))
        self.power = self.enterContext(patch.object(backup, "on_ac_power", return_value=True))

    def invoke(self, operation, force=False):
        self.path.write_text(json.dumps(self.policy))
        return backup.execute(SimpleNamespace(operation=operation, policy=self.path, source=self.source,
                              state=self.state, restic="restic", run_state=None, force=force))

    def at(self, instant, operation="automatic", force=False):
        self.now = datetime.fromisoformat(instant).timestamp()
        return self.invoke(operation, force)

    def snapshots(self):
        return {path.name for path in (self.repository / "snapshots").iterdir()}

    def test_partial_reads_preserve_history_during_manual_and_automatic_maintenance(self):
        backend = self.remote()
        self.policy["roots"].append({"path": "optional"})
        self.invoke("backup")
        history = self.snapshots()
        self.assertEqual(len(history), 1)
        optional = self.source / "optional"
        optional.mkdir()
        early, late = optional / "early", optional / "late"
        original = backup.restic

        def vanish(binary, arguments, *args, **kwargs):
            if arguments[0] == "backup":
                # A missing input at startup sets exit 3. A file lost after
                # Restic locks the repo also yields a structured scan error.
                early.unlink()
                backend.vanish_on_lock = late
            return original(binary, arguments, *args, **kwargs)

        with patch.object(backup, "restic", side_effect=vanish) as command:
            for operation in ("backup", "maintenance"):
                early.write_text("temporary")
                late.write_text("temporary")
                if operation == "backup":
                    self.invoke(operation)
                else:
                    with self.assertRaisesRegex(RuntimeError, "partial"):
                        self.invoke(operation)
                saved = backup.read_record(self.success)
                self.assertTrue(saved["partialReadWarning"])
                self.assertRegex(saved["snapshot"], r"^[0-9a-f]{64}$")
                self.assertEqual(saved["policyHash"], backup.policy_hash(self.policy))
                self.assertNotIn(saved["snapshot"], history)
                history.add(saved["snapshot"])
                self.assertEqual(self.snapshots(), history)
                if operation == "backup":
                    with self.assertRaisesRegex(RuntimeError, "partial"):
                        self.invoke("automatic")
                    self.assertEqual(backup.read_record(self.success), saved)
                    self.assertEqual(self.snapshots(), history)
        self.assertNotIn("forget", [call.args[1][0] for call in command.call_args_list])
        self.assertFalse((self.state / "maintenance-success.json").exists())
        self.invoke("backup")
        clean = backup.read_record(self.success)
        self.assertNotIn("partialReadWarning", clean)
        self.invoke("automatic")
        self.assertEqual(self.snapshots(), {clean["snapshot"]})

    def test_automatic_prune_requires_current_policy_and_full_snapshot_id(self):
        self.invoke("backup")
        first = backup.read_record(self.success)
        (self.source / "additional").write_text("new requirement")
        self.policy["roots"].append({"path": "additional", "required": True})
        with self.assertRaisesRegex(RuntimeError, "current policy"):
            self.invoke("automatic")
        self.assertEqual(backup.read_record(self.success), first)
        self.assertEqual(self.snapshots(), {first["snapshot"]})

        self.invoke("backup")
        current = backup.read_record(self.success)
        self.assertNotEqual(current["policyHash"], first["policyHash"])
        history = {first["snapshot"], current["snapshot"]}
        self.assertEqual(self.snapshots(), history)
        backup.atomic_json(self.success, current | {"snapshot": current["snapshot"][:8]})
        with self.assertRaisesRegex(RuntimeError, "snapshot ID"):
            self.invoke("automatic")
        self.assertEqual(self.snapshots(), history)
        backup.atomic_json(self.success, current)
        self.policy["schedule"]["offsetMinutes"] = 1
        self.invoke("automatic")
        self.assertEqual(backup.read_record(self.success), current)
        self.assertEqual(self.snapshots(), {current["snapshot"]})
        self.assertEqual(backup.read_record(self.state / "maintenance-result.json")["result"], "success")

    def test_repository_policy_survives_restarts_and_manual_work(self):
        state, definition, at = self.state, self.policy, self.at
        definition["schedule"]["windows"].insert(1, {"start": "20:00", "end": "23:30", "maintenance": False})
        definition["automatic"].update(backupAttemptsPerWindow=1, heavySpacingSeconds=86400,
                                       retryIntervalSeconds={"check": 86400})
        definition["health"] = {"check": 21 * 86400}

        def status():
            self.path.write_text(json.dumps(definition))
            targets = {"limited": {"policyFile": str(self.path)}}
            return health.status(self.root, targets, self.now)["repositories"]["limited"]

        with patch.dict(os.environ, RESTIC_REPOSITORY=str(self.root / "offline")), self.assertRaises(RuntimeError):
            at("2027-03-15T03:00:00+00:00")
        self.assertEqual(at("2027-03-15T03:30:00+00:00"), "backup attempt limit for this window")
        backup.record_result(state, {"operation": "backup", "result": "skipped", "reason": "repository busy"})
        self.assertEqual(at("2027-03-15T03:45:00+00:00"), "backup attempt limit for this window")
        at("2027-03-15T03:46:00+00:00", "backup")
        morning = backup.read_record(self.success)
        at("2027-03-15T12:30:00+00:00")
        self.assertNotEqual(backup.read_record(self.success)["window"], morning["window"])
        eligible = status()["automatic"]["backup"]["nextEligibleAt"]
        self.assertEqual(eligible, datetime.fromisoformat("2027-03-15T13:10:00+00:00").timestamp())

        original = backup.run_operation

        def unavailable_check(*args, **kwargs):
            if args[3] == "check":
                with patch.dict(os.environ, RESTIC_REPOSITORY=str(self.root / "offline")):
                    return original(*args, **kwargs)
            return original(*args, **kwargs)

        with patch.object(backup, "run_operation", side_effect=unavailable_check), self.assertRaises(RuntimeError):
            at("2027-03-15T13:30:00+00:00")
        evening = backup.read_record(self.success)
        self.assertEqual(evening["window"], "2027-03-15:21:10:23:00")
        failed = backup.read_record(state / "check-attempt.json")
        at("2027-03-15T13:40:00+00:00")
        self.assertEqual(backup.read_record(state / "check-attempt.json"), failed)
        at("2027-03-15T13:45:00+00:00", "restore-test")
        self.assertEqual(at("2027-03-15T13:46:00+00:00", "restore-test"), "recent successful run")
        at("2027-03-15T13:47:00+00:00", "restore-test", force=True)
        manual = backup.read_record(state / "restore-test-attempt.json")
        (self.source / "added.txt").write_text("included in the next backup")
        definition["roots"].append({"path": "added.txt", "required": True})
        for instant in ("2027-03-15T13:48:00+00:00", "2027-03-15T15:10:00+00:00"):
            at(instant)
            self.assertEqual(backup.read_record(self.success), evening)
        at("2027-03-16T03:00:00+00:00")
        self.assertGreater(backup.read_record(self.success)["time"], failed["finished"])
        at("2027-03-16T13:30:00+00:00")
        self.assertEqual(backup.read_record(state / "restore-test-attempt.json"), manual)
        self.assertEqual(backup.read_record(state / "check-attempt.json"), failed)
        eligible = status()["automatic"]["maintenance"]["nextEligibleAt"]
        self.assertIsInstance(eligible, int)
        checks.expect(eligible == manual["started"] + 86400, "spacing", eligible)
        at("2027-03-16T14:00:00+00:00")
        self.assertEqual(backup.read_record(state / "maintenance-result.json")["result"], "success")
        self.assertEqual(backup.read_record(state / "check-attempt.json"), failed)
        at("2027-03-17T14:01:00+00:00")
        progress = backup.read_record(state / "check-success.json")
        self.assertEqual(progress["nextPartition"], 2)
        definition["minimumIntervalSeconds"]["check"] = 14 * 86400
        definition["automatic"]["heavySpacingSeconds"] = 2 * 86400
        actual = status()
        self.assertEqual(actual["check"]["state"], "fresh")
        self.assertEqual(actual["check"]["partition"], 1)
        self.assertEqual(actual["automatic"]["check"]["nextEligibleAt"], int(self.now + 14 * 86400))
        self.assertEqual(backup.read_record(state / "check-success.json"), progress)
        self.assertEqual((self.restore() / "added.txt").read_text(), "included in the next backup")

    def test_window_retries_and_due_maintenance_use_independent_clocks(self):
        os.environ["TZ"] = "America/New_York"
        state, policy, at = self.state, self.policy, self.at
        policy["schedule"]["offsetMinutes"] = 5
        policy["retention"] = ["--keep-last", "2"]
        self.power.return_value = False
        for day in ("2026-07-01", "2026-11-09"):
            checks.expect(at(day + "T02:12:00+00:00") == "outside backup window", "window", day)
            at(day + "T03:00:00+00:00")
            morning = backup.read_record(self.success)
            self.assertTrue(morning["window"].startswith(day + ":"))
            at(day + "T03:15:00+00:00")
            self.assertEqual(backup.read_record(self.success), morning)
            self.assertEqual(at(day + "T05:00:00+00:00"), "outside backup window")
        with patch.dict(os.environ, RESTIC_REPOSITORY=str(self.root / "offline")), self.assertRaises(RuntimeError):
            at("2026-11-09T13:15:00+00:00")
        self.assertEqual(backup.read_record(self.success), morning)
        at("2026-11-09T13:30:00+00:00")
        evening = backup.read_record(self.success)
        self.assertNotEqual(evening["window"], morning["window"])
        heavy = ("check", "restore-test", "maintenance")
        checks.expect(not any((state / f"{op}-result.json").exists() for op in heavy), "power")
        self.power.return_value = True
        at("2026-11-09T13:45:00+00:00")
        self.assertEqual(backup.read_record(self.success), evening)
        for operation in heavy:
            self.assertEqual(backup.read_record(state / f"{operation}-result.json")["result"], "success")
        successes = {op: backup.read_record(backup.success_path(state, op)) for op in heavy}
        (self.source / "added.txt").write_text("newly selected data")
        policy["roots"].append({"path": "added.txt", "required": True})
        at("2026-11-11T13:45:00+00:00")
        for operation, previous in successes.items():
            self.assertEqual(backup.read_record(backup.success_path(state, operation)), previous)
        at("2026-11-16T13:45:00+00:00")
        checked = backup.read_record(state / "check-success.json")
        self.assertEqual((checked["time"], checked["checkedPartition"]), (self.now, 2))
        self.assertEqual(backup.read_record(state / "restore-success.json")["time"], self.now)
        self.assertEqual(backup.read_record(state / "maintenance-success.json"), successes["maintenance"])
        policy["minimumIntervalSeconds"]["check"] = 0

        def finish_late(*args, **kwargs):
            result = original(*args, **kwargs)
            self.now += 120
            return result

        original = backup.run_operation
        (state / "restore-success.json").unlink()
        restore_result = state / "restore-test-result.json"
        restored = backup.read_record(restore_result)
        self.assertEqual((restored["started"], restored["finished"]), (self.now, self.now))
        with patch.object(backup, "run_operation", side_effect=finish_late) as operations:
            at("2026-11-16T14:59:00+00:00")
        checks.expect([call.args[3] for call in operations.call_args_list] == ["check"]
                      and backup.read_record(restore_result) == restored, "window", "after check")

        policy["minimumIntervalSeconds"]["check"] = 7 * 86400
        at("2026-12-10T03:00:00+00:00", "check")
        maintained = backup.read_record(state / "maintenance-success.json")
        with patch.object(backup, "run_operation", side_effect=finish_late), patch.object(backup, "restic", wraps=backup.restic) as restic:
            at("2026-12-10T14:59:00+00:00")
        current = backup.read_record(state / "maintenance-success.json")
        commands = [call.args[1][0] for call in restic.call_args_list]
        checks.expect(commands == ["backup"] and current == maintained, "window", "after backup")
        if current != maintained:
            self.assertGreater(current["time"], maintained["time"])
            self.assertEqual(commands.count("check"), 1)
            policy["minimumIntervalSeconds"]["maintenance"] = 0
        with patch.object(backup, "restic", wraps=backup.restic) as restic:
            at("2026-12-11T13:30:00+00:00")
        self.assertEqual([c.args[1] for c in restic.call_args_list if c.args[1][0] == "check"], [["check"]])
        self.assertGreater(backup.read_record(state / "maintenance-success.json")["time"], maintained["time"])
        destination = self.restore()
        self.assertEqual((destination / "canary").read_text(), "recoverable")
        self.assertEqual((destination / "added.txt").read_text(), "newly selected data")


class ResticCommandTest(RepositoryTest):
    def command(self, operation):
        return [sys.executable, ROOT / "scripts/backup/runner.py", operation,
                "--policy", self.path, "--source", self.source, "--state", self.state]

    def run_cli(self, operation, override=None, success=True):
        result = subprocess.run(self.command(operation), env=override, check=False, capture_output=True, timeout=45)
        log = self.state / "last-command.log"
        self.assertEqual(result.returncode, 0 if success else 1, result.stderr.decode() + (log.read_text() if log.exists() else ""))
        return backup.read_record(self.state / f"{operation}-result.json")

    def test_remote_checks_and_cancellation_preserve_recovery(self):
        source, repository, state = self.source, self.repository, self.state
        for i in range(500):
            directory = source / f"directory-{i}"
            directory.mkdir()
            (directory / "document").write_bytes((f"contents-{i}" * 100).encode())
        subprocess.run(["restic", "backup", "."], cwd=source, check=True, capture_output=True)
        backend = self.remote()
        self.path.write_text(json.dumps({"host": "fixture", "roots": [{"path": "directory-0", "required": True}],
                                         "checkPartitions": 1, "recoverStaleLocks": True}))
        run = self.run_cli
        run("backup")  # Populate the persistent cache before testing checks.
        subprocess.run(["restic", "check", "--no-cache"], check=True, capture_output=True)
        uncached = backend.data_reads
        backend.data_reads = 0
        run("check")
        self.assertGreater(uncached, 500)
        self.assertLess(backend.data_reads * 20, uncached)
        good = (state / "check-success.json").read_bytes()
        pack = next(p for p in (repository / "data").rglob("*") if p.is_file())
        contents = pack.read_bytes()
        pack.chmod(0o600)
        pack.write_bytes(bytes([contents[0] ^ 1]) + contents[1:])
        failed = run("check", success=False)
        self.assertEqual(failed["resticExitCode"], 1)
        self.assertEqual((state / "check-success.json").read_bytes(), good)
        pack.write_bytes(contents)

        for group in (False, True):
            with self.subTest(signal_process_group=group):
                backend.pause_reads()
                process = subprocess.Popen(self.command("check"), stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, start_new_session=True)
                try:
                    self.assertTrue(backend.reading.wait(15))
                    self.assertTrue(list((repository / "locks").iterdir()))
                    started = time.monotonic()
                    (os.killpg if group else os.kill)(process.pid, signal.SIGTERM)
                    stdout, stderr = process.communicate(timeout=30)
                    elapsed = time.monotonic() - started
                    self.assertEqual(process.returncode, 130, stdout + stderr)
                    self.assertEqual(list((repository / "locks").iterdir()), [])
                    self.assertEqual((state / "check-success.json").read_bytes(), good)
                    checks.expect(elapsed < 10, "cancellation", elapsed)
                finally:
                    backend.release.set()
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.communicate()

        # A killed owner leaves a real remote lock for the next backup to recover.
        backend.pause_reads()
        owner = subprocess.Popen(["restic", "check"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(backend.reading.wait(15))
            failed = run("backup", success=False)
            self.assertEqual(failed["resticExitCode"], 11)
            self.assertTrue(list((repository / "locks").iterdir()))
        finally:
            owner.kill()
            owner.wait()
            backend.release.set()
        run("backup")
        self.assertEqual(list((repository / "locks").iterdir()), [])
        restored = self.restore()
        self.assertEqual((restored / "directory-0/document").read_bytes(), (source / "directory-0/document").read_bytes())

    def test_independent_repositories_restore_and_failed_check_progress(self):
        root, source, run = self.root, self.source, self.run_cli
        (source / "data").mkdir(parents=True)
        contents = {name: ("value:" + name).encode() for name in ["canary", "# note", "[literal]*?.txt", "with\nnewline", "密码", "-flag"]}
        for name, value in contents.items():
            (source / "data" / name).write_bytes(value)
        (source / "data/Cache").mkdir()
        (source / "data/Cache/invalid").write_text("do not save")
        (source / "data/link").symlink_to("/outside/never-follow")
        (source / "identity").mkdir()
        (source / "identity/secret.key").write_text("synthetic identity")
        (source / "identity/secret.key").chmod(0o600)
        (source / "identity/derived.conf").write_text("generated configuration")
        self.path.write_text(json.dumps({
            "host": "synthetic-host", "checkPartitions": 2, "retention": ["--keep-last", "1"],
            "roots": [{"path": "data", "required": True, "excludeNames": ["Cache"]},
                      {"path": "identity", "includePaths": ["*.key"]}, {"path": "optional-app"}, {"path": "protected/data"}],
            "canary": {"path": "data/canary", "sha256": backup.hashlib.sha256(contents["canary"]).hexdigest()},
        }))
        offline = os.environ | {"RESTIC_REPOSITORY": str(root / "missing-repository")}
        for index in range(3):
            if index:
                os.environ["RESTIC_REPOSITORY"] = str(root / f"repo-{index}")
                subprocess.run(["restic", "init"], check=True, capture_output=True)
            self.state = state = root / f"state-{index}"
            # Existing untagged history belongs to an independently managed retention group.
            historical = subprocess.run(["restic", "backup", "--json", "--host", "synthetic-host", "--time", "2024-01-01 00:00:00", "data"], cwd=source, check=True, capture_output=True)
            historic_id = next(json.loads(line)["snapshot_id"] for line in historical.stdout.splitlines() if json.loads(line).get("message_type") == "summary")
            if index == 1:
                run("backup", offline, success=False)
                self.assertFalse((state / "backup-success.json").exists())
            run("backup")
            if index == 0:
                first = json.loads((state / "backup-success.json").read_text())
                (source / "data/new-file").write_text("new")
                run("backup")
                second = json.loads((state / "backup-success.json").read_text())
                snapshot, = json.loads(subprocess.check_output(["restic", "snapshots", "--json", second["snapshot"]]))
                self.assertEqual(snapshot["parent"], first["snapshot"])
                self.assertEqual(snapshot["summary"]["files_new"], 1)
                self.assertEqual(snapshot["summary"]["files_unmodified"], len(contents) + 1)
                subprocess.run(["restic", "forget", first["snapshot"]], check=True, capture_output=True)
                run("backup")
            self.assertIn("optional-app", json.loads((state / "backup-success.json").read_text())["missingOptional"])
            before_cleanup = subprocess.check_output(["restic", "snapshots", "--json"])
            run("maintenance", offline, success=False)
            self.assertEqual(subprocess.check_output(["restic", "snapshots", "--json"]), before_cleanup)
            if index == 0:
                success_before = (state / "backup-success.json").read_bytes()
                (source / "data/unreadable").write_text("must remain recoverable")
                (source / "protected").mkdir()
                (source / "protected/data").write_text("optional does not mean unreadable")
                for unreadable in (source / "data/unreadable", source / "protected"):
                    mode = unreadable.stat().st_mode
                    unreadable.chmod(0)
                    try:
                        run("maintenance", success=False)
                        self.assertEqual((state / "backup-success.json").read_bytes(), success_before)
                        after_failure = json.loads(subprocess.check_output(["restic", "snapshots", "--json"]))
                        self.assertTrue({item["id"] for item in json.loads(before_cleanup)} <= {item["id"] for item in after_failure})
                    finally:
                        unreadable.chmod(mode)
                (source / "data/unreadable").unlink()
                shutil.rmtree(source / "protected")
            run("maintenance")
            snapshots = json.loads(subprocess.check_output(["restic", "snapshots", "--json"]))
            self.assertTrue(any(item["id"].startswith(historic_id) for item in snapshots))
            self.assertEqual(len([item for item in snapshots if "site:synthetic-host" in item.get("tags", [])]), 1)
            run("restore-test")
            run("check")
            before = (state / "check-success.json").read_bytes()
            self.assertEqual(json.loads(before)["nextPartition"], 2)
            run("check", offline, success=False)
            self.assertEqual((state / "check-success.json").read_bytes(), before)
            run("check")
            self.assertEqual(json.loads((state / "check-success.json").read_text())["nextPartition"], 1)
            destination = self.restore()
            for name, value in contents.items():
                self.assertEqual((destination / "data" / name).read_bytes(), value)
            self.assertFalse((destination / "data/Cache").exists())
            self.assertEqual(os.readlink(destination / "data/link"), "/outside/never-follow")
            self.assertEqual(sorted(p.name for p in (destination / "identity").iterdir()), ["secret.key"])
            self.assertEqual((destination / "identity/secret.key").read_text(), "synthetic identity")
            self.assertEqual((destination / "identity/secret.key").stat().st_mode & 0o777, 0o600)
            self.assertEqual((state / "last-command.log").stat().st_mode & 0o077, 0)


if __name__ == "__main__":
    checks.run_tests("repository")
