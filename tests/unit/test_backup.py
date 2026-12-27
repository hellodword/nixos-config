"""Backup selection, cost accounting and public recovery status."""
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from tests.support import load_script
from tests.upgrade import checks

backup = load_script("backup/runner.py")
health = load_script("backup/health.py")
notify = load_script("backup/notify.py")
notification_bootstrap = load_script("notifications/bootstrap.py")


class SelectionTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "data").mkdir()
        (self.root / "data/keep").write_text("important")

    def test_policy_hash_covers_only_the_versioned_selection(self):
        policy = {"host": "fixture", "roots": [{"path": "data"}]}
        digest = backup.policy_hash(policy)
        self.assertEqual(digest, "v1:64b16a54d48eb85242e45ce3fa6623904677132c0d3be1a5dc7316aa67d94979")
        rule = {"path": "data", "required": False, "includePaths": [], "excludeNames": [], "excludePaths": []}
        adjusted = policy | {"roots": [rule], "schedule": {"offsetMinutes": 5}, "health": {"backup": 500},
                             "minimumIntervalSeconds": {"check": 30}, "automatic": {"enable": False}}
        self.assertEqual(backup.policy_hash(adjusted), digest)
        self.assertNotEqual(backup.policy_hash(policy | {"host": "another"}), digest)
        for change in ({"path": "files"}, {"required": True}, {"includePaths": ["*.key"]},
                       {"excludeNames": ["Cache"]}, {"excludePaths": ["tmp/*"]}):
            with self.subTest(change=change):
                self.assertNotEqual(backup.policy_hash(policy | {"roots": [rule | change]}), digest)
        with self.assertRaises(ValueError):
            backup.policy_hash(policy | {"roots": [{"path": "data/../other"}]})

    def test_required_nodes_follow_selection_without_changing_the_plan(self):
        (self.root / "data/empty").mkdir()
        (self.root / "data/link").symlink_to("/outside")
        (self.root / "data/zero").touch()
        (self.root / "data/skip").write_text("excluded")
        (self.root / "optional").write_text("other")
        policy = {"roots": [{"path": "data", "required": True, "excludeNames": ["skip"]},
                            {"path": "optional"}, {"path": "absent"}]}
        plan, nodes = backup.select_with_required(self.root, policy)
        self.assertEqual(nodes, {"data/empty": "dir", "data/keep": "file", "data/link": "symlink",
                                 "data/zero": "file"})
        self.assertEqual(plan, {"paths": [*sorted(nodes), "optional"], "bytes": len(b"importantother"),
                                "missingOptional": ["absent"]})
        self.assertEqual(backup.select(self.root, policy), plan)

    def test_plan_accounts_for_selected_bytes_and_optional_roots(self):
        for name in ("Cache/blob", "generated/nested/result", "archive/notes"):
            path = self.root / "data" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("contents")
        (self.root / "data/link").symlink_to("/outside/saved-as-link")
        plan = backup.select(self.root, {"roots": [
            {"path": "data", "required": True, "excludeNames": ["Cache"], "excludePaths": ["generated/*"]},
            {"path": "optional-app"},
        ]})
        self.assertEqual(plan, {"paths": ["data/archive/notes", "data/keep", "data/link"],
                                "bytes": len(b"importantcontents"), "missingOptional": ["optional-app"]})
        with self.assertRaises(ValueError):
            backup.select(self.root, {"roots": [{"path": "optional-app", "required": True}]})
        (self.root / "empty-required").mkdir()
        with self.assertRaisesRegex(ValueError, "required backup root selected no non-empty content"):
            backup.select(self.root, {"roots": [
                {"path": "data", "required": True},
                {"path": "empty-required", "required": True},
            ]})
        with self.assertRaisesRegex(ValueError, "required backup root selected no non-empty content"):
            backup.select(self.root, {"roots": [
                {"path": "data", "required": True},
                {"path": "empty-required", "required": True, "includePaths": ["ssh_host_*_key"]},
            ]})

    def test_invalid_scope_is_rejected_before_reading_data(self):
        (self.root / "alias").symlink_to(self.root / "data", target_is_directory=True)
        scopes = [[{"path": value}] for value in
                  ("../data", "/data", "data/../data", "", "data//keep", "alias/keep", "absent")]
        scopes.append([{"path": "data"}, {"path": "data/keep"}])
        for roots in scopes:
            with self.subTest(roots=roots), self.assertRaises(ValueError):
                backup.select(self.root, {"roots": roots})


class HealthTest(unittest.TestCase):
    def test_invalid_schedules_do_not_hide_other_repositories(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            window = {"start": "09:00", "end": "11:00", "maintenance": True}
            targets = {}
            for name, zone, start in (("zone", "Invalid/Zone", "09:00"),
                                      ("time", "UTC", "27:00"), ("ready", "UTC", "09:00")):
                directory = root / ("site-backup-" + name)
                directory.mkdir()
                policy = directory / "policy.json"
                backup.atomic_json(policy, {"schedule": {"timeZone": zone, "windows": [window | {"start": start}]}})
                backup.atomic_json(directory / "backup-success.json", {"time": 100})
                targets[name] = {"policyFile": str(policy)}
            report = health.status(root, targets, 101)
            self.assertEqual((report["fresh"], report["total"]), (1, 3))
            for name in ("zone", "time"):
                self.assertEqual(report["repositories"][name]["backup"]["state"], "failed")
                self.assertIn("scheduleError", report["repositories"][name])
            self.assertEqual(report["repositories"]["ready"]["backup"]["state"], "fresh")

    def test_target_health_preserves_history_across_policy_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            policy = root / "policy.json"
            policy.write_text(json.dumps({"roots": [{"path": "data"}], "checkPartitions": 12}))
            directory = root / "site-backup-primary"
            directory.mkdir()
            now = 2_000_000
            backup.atomic_json(directory / "health-observed.json", {"time": now - 86400})
            for operation, ago in (("backup", 100), ("check", 15 * 86400), ("restore", 200)):
                (directory / (operation + "-success.json")).write_text(json.dumps(
                    {"time": now - ago, "checkedPartition": 3, "partitions": 12}))
            delivered = {"id": "checked", "operation": "check", "result": "success",
                         "deliveredChannels": ["bark"], "finished": now - 15 * 86400}
            backup.atomic_json(directory / "check-notification.json", delivered)
            targets = {"primary": {"policyFile": str(policy)}}
            def report(at=now):
                return health.status(root, targets, at)
            initial = report()
            self.assertEqual(initial["fresh"], 1)
            self.assertEqual(initial["repositories"]["primary"], {
                "backup": {"ageSeconds": 100, "state": "fresh"},
                "check": {"ageSeconds": 15 * 86400, "state": "stale", "partition": 3, "partitions": 12},
                "canaryRestore": {"ageSeconds": 200, "state": "fresh"},
                "maintenance": {"ageSeconds": None, "state": "pending", "dueAt": now + 44 * 86400},
                "notifications": {"check": delivered}, "results": {}})
            policy.write_text(json.dumps({"roots": [{"path": "different-data"}], "checkPartitions": 12}))
            self.assertEqual(report(), initial)
            self.assertEqual(report(at=now + 44 * 86400 + 1)["repositories"]["primary"]["maintenance"]["state"], "stale")
            new_target = health.status(root, {"replacement": {"policyFile": str(policy)}}, now)["repositories"]["replacement"]
            self.assertEqual(new_target["backup"], {"ageSeconds": None, "state": "pending", "dueAt": now + 36 * 3600})
            failed = {"id": "failed", "operation": "backup", "result": "failure", "finished": now}
            backup.record_result(directory, failed)
            self.assertEqual(report()["repositories"]["primary"]["backup"]["state"], "failed")
            completed = {"id": "completed", "operation": "backup", "result": "success", "finished": now + 10}
            backup.record_result(directory, completed)
            backup.atomic_json(directory / "backup-success.json", {"time": now + 10})
            self.assertEqual(report(at=now + 10)["repositories"]["primary"]["backup"]["state"], "fresh")
            manifest = root / "targets.json"
            manifest.write_text(json.dumps(targets))
            output = root / "status.json"
            subprocess.run([sys.executable, health.__file__, "--state-root", str(root),
                            "--targets", str(manifest), "--output", str(output)], check=True, capture_output=True)
            published = json.loads(output.read_text())["repositories"]["primary"]
            self.assertEqual(published["results"]["backup"]["id"], "completed")
            self.assertEqual(published["notifications"]["check"], delivered)
            (directory / "backup-success.json").write_text("interrupted write")
            self.assertEqual(report()["repositories"]["primary"]["backup"]["state"], "unknown")


class CoordinatorTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "site-backup-primary"
        self.state.mkdir()
        self.policy = self.root / "policy.json"
        self.runtime = self.root / "run.json"
        self.now = int(datetime(2020, 3, 16, 10, tzinfo=timezone.utc).timestamp())
        backup.atomic_json(self.policy, {
            "host": "fixture", "automatic": {"heavySpacingSeconds": 86400},
            "schedule": {"timeZone": "UTC", "windows": [
                {"start": "09:00", "end": "11:00", "maintenance": True}]},
        })
        backup.atomic_json(self.state / "backup-success.json", {"time": self.now - 60})

    def report(self):
        targets = {"primary": {"policyFile": str(self.policy)}}
        return health.status(self.root, targets, self.now)["repositories"]["primary"]

    def start(self, operation="backup", **fields):
        record = backup.new_attempt(operation) | {"started": self.now, "result": "running"} | fields
        backup.record_start(self.state, record)
        return record

    def test_failure_remains_visible_through_interrupted_retries(self):
        failed = self.start() | {"result": "failure", "finished": self.now}
        backup.record_result(self.state, failed)
        retry = self.start()
        self.assertEqual(self.report()["backup"]["state"], "failed")
        backup.atomic_json(self.runtime, retry)
        with patch.dict(os.environ, SERVICE_RESULT="timeout"):
            notify.finalize(self.state, self.runtime)
        self.assertEqual(self.report()["backup"]["state"], "failed")
        self.start(bootId="earlier-boot")
        after_boot = self.report()
        self.assertEqual(after_boot["current"]["result"], "interrupted")
        self.assertEqual(after_boot["attempts"]["backup"]["result"], "interrupted")
        self.assertEqual(after_boot["backup"]["state"], "failed")
        self.assertEqual(after_boot["automatic"]["backup"]["nextEligibleAt"], self.now)
        success = self.start() | {"result": "success", "finished": self.now}
        backup.atomic_json(self.state / "backup-success.json", {"time": self.now})
        backup.record_result(self.state, success)
        self.assertEqual(self.report()["backup"]["state"], "fresh")

    def test_delayed_finalizer_cannot_replace_a_newer_attempt_in_the_same_second(self):
        old = self.start()
        backup.atomic_json(self.runtime, old)
        active = self.start()
        notify.finalize(self.state, self.runtime)
        self.assertEqual(backup.attempt(self.state, "backup"), active)
        self.assertFalse((self.state / "backup-pending.json").exists())
        success = active | {"result": "success", "finished": self.now}
        backup.record_result(self.state, success)
        backup.atomic_json(self.state / "current.json", success)
        backup.atomic_json(self.runtime, old)
        notify.finalize(self.state, self.runtime)
        report = self.report()
        self.assertEqual(report["current"], success)
        self.assertEqual(report["results"]["backup"], success)
        self.assertEqual(report["notifications"]["backup"]["id"], active["id"])
        self.assertEqual(report["backup"]["state"], "fresh")

    def test_new_attempt_between_finalizer_read_and_current_write(self):
        old = self.start()
        backup.atomic_json(self.runtime, old)
        active = backup.new_attempt("backup") | {"result": "running"}

        def publish(path, record):
            if path == self.state / "current.json":
                backup.record_start(self.state, active)
            backup.atomic_json(path, record)

        with patch.object(notify, "atomic_json", side_effect=publish):
            notify.finalize(self.state, self.runtime)
        self.assertEqual(self.report()["current"], active)
        self.assertEqual(backup.attempt(self.state, "backup"), active)

    def test_failed_backup_supersedes_same_window_success_for_pruning(self):
        backup.atomic_json(self.state / "backup-success.json",
                           {"time": self.now - 60, "window": "2020-03-16:09:00:11:00"})
        failed = self.start() | {"result": "failure", "resticExitCode": 3, "finished": self.now}
        backup.record_result(self.state, failed)
        args = SimpleNamespace(operation="automatic", policy=self.policy, state=self.state, run_state=None)
        with patch.object(backup.time, "time", return_value=self.now), \
                patch.object(backup, "on_ac_power", return_value=True), \
                patch.object(backup, "run_operation") as run:
            self.assertEqual(backup.execute(args), "retry interval")
            run.assert_not_called()

    def test_spacing_ignores_previous_boot_and_skipped_work(self):
        self.start("check", bootId="earlier-boot")
        maintenance = self.start("maintenance")
        backup.record_result(self.state, maintenance | {"result": "skipped", "finished": self.now})
        decisions = self.report()["automatic"]
        self.assertEqual(decisions["check"]["nextEligibleAt"], self.now)
        self.assertEqual(decisions["restore-test"]["nextEligibleAt"], self.now)
        self.start("check")
        self.assertEqual(self.report()["automatic"]["restore-test"]["nextEligibleAt"], self.now + 86400)

    def overlapping_windows(self):
        policy = backup.read_record(self.policy)
        policy["retention"] = ["--keep-last", "1"]
        policy["automatic"]["backupAttemptsPerWindow"] = 1
        policy["schedule"]["windows"].insert(0, {"start": "08:00", "end": "12:00", "maintenance": False})
        backup.atomic_json(self.policy, policy)

    def test_resuming_an_overlapping_window_preserves_its_attempt_limit(self):
        self.overlapping_windows()
        for window in ("08:00:12:00", "09:00:11:00"):
            record = self.start(host="fixture", window="2020-03-16:" + window)
            backup.record_result(self.state, record | {"result": "failure", "finished": self.now})
        self.now += 65 * 60
        decision = self.report()["automatic"]["backup"]
        self.assertEqual(decision["reason"], "backup attempt limit for this window")

    def test_overlapping_targets_have_independent_heavy_work(self):
        self.overlapping_windows()
        other = self.root / "site-backup-other"
        other.mkdir()
        for directory in (self.state, other):
            backup.atomic_json(directory / "backup-success.json", {
                "time": self.now - 60, "window": "2020-03-16:09:00:11:00", "snapshot": "a" * 64,
                "policyHash": backup.policy_hash(backup.read_record(self.policy)), "requiredNodes": {},
            })
        self.start("check")
        for operation in ("check", "restore-test"):
            backup.record_result(other, backup.new_attempt(operation) | {
                "started": self.now - 2 * 86400, "finished": self.now - 2 * 86400, "result": "success",
            })
        args = SimpleNamespace(operation="automatic", policy=self.policy, state=self.state,
                               restic="restic", run_state=None)
        with patch.object(backup.time, "time", return_value=self.now), \
                patch.object(backup, "on_ac_power", return_value=True), \
                patch.object(backup, "verify_snapshot_nodes") as verify, \
                patch.object(backup, "restic") as restic:
            backup.execute(args)
            restic.assert_not_called()
            args.state = other
            backup.execute(args)
        verify.assert_called_once_with("restic", "a" * 64, {}, other, recovery_lock=None)
        self.assertEqual([call.args[1][0] for call in restic.call_args_list], ["forget", "check"])
        self.assertIn("--prune", restic.call_args_list[0].args[1])
        self.assertEqual(backup.attempt(other, "maintenance")["result"], "success")

    def test_prune_requires_a_complete_success_record_even_after_a_fresh_backup(self):
        policy = backup.read_record(self.policy) | {"roots": [{"path": "document", "required": True}],
                                                   "retention": ["--keep-last", "1"]}
        args = SimpleNamespace(state=self.state, restic="restic", run_state=None)
        metadata = {"host": "fixture", "window": "2020-03-16:09:00:11:00"}
        success = metadata | {"snapshot": "a" * 64, "policyHash": backup.policy_hash(policy),
                              "requiredNodes": {"document": "file"}}
        invalid = [{key: value for key, value in success.items() if key != field}
                   for field in ("snapshot", "policyHash", "requiredNodes")]
        invalid.extend(success | {"requiredNodes": nodes} for nodes in (
            {}, [], {"document": ["file"]}, {"document": "socket"},
        ))
        invalid.extend(success | {"snapshot": value} for value in ("a" * 8, "A" * 64, "g" * 64, 123))
        invalid.extend([success | {"policyHash": "v1:" + "b" * 64}, success | {"partialReadWarning": True}])
        with patch.object(backup.time, "time", return_value=self.now), \
                patch.object(backup, "on_ac_power", return_value=True), \
                patch.object(backup, "backup", return_value=False) as fresh, \
                patch.object(backup, "verify_snapshot_nodes") as verify, \
                patch.object(backup, "restic") as restic:
            for record in invalid:
                backup.atomic_json(self.state / "backup-success.json", record)
                for reuse in (False, True):
                    with self.subTest(record=record, reuse=reuse), self.assertRaises(RuntimeError):
                        backup.run_operation(args, policy, metadata, "maintenance", reuse_backup=reuse)
            backup.atomic_json(self.state / "backup-success.json", success)
            fresh.return_value = True
            with self.assertRaisesRegex(RuntimeError, "partial"):
                backup.run_operation(args, policy, metadata, "maintenance")
        verify.assert_not_called()
        restic.assert_not_called()

    def test_busy_repository_skips_but_coordinator_setup_failure_is_unhealthy(self):
        command = [sys.executable, backup.__file__, "automatic", "--source", str(self.root),
                   "--state", str(self.state), "--policy", str(self.policy), "--run-state", str(self.runtime)]
        lock = self.state / "lock"
        with lock.open("a") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            subprocess.run(command, check=True, capture_output=True, timeout=10)
        skipped = backup.read_record(self.runtime)
        self.assertEqual((skipped["result"], skipped["bootId"]), ("skipped", backup.boot_id()))
        self.assertEqual(self.report()["backup"]["state"], "fresh")
        lock.unlink()
        lock.symlink_to(self.root)
        result = subprocess.run(command, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        report = self.report()
        self.assertEqual(report["results"]["backup"]["phase"], "setup")
        self.assertEqual(report["backup"]["state"], "failed")
        self.assertTrue(report["notifications"]["backup"]["pending"])


class DeliveryTest(unittest.TestCase):
    def test_latest_result_survives_offline_delivery_and_concurrent_completion(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            first = {"id": "first", "operation": "backup", "result": "failure", "finished": 1,
                     "phase": "selection-and-backup", "resticExitCode": 11,
                     "error": "Fatal: repository is locked at https://synthetic:credential@fixture.invalid/private?token=hidden"}
            latest = first | {"id": "latest", "result": "success", "finished": 2}
            backup.record_result(state, first)
            offline = SimpleNamespace(stdout=json.dumps({"channels": [{"channel": "bark", "delivered": False}]}))
            with patch.object(notify.subprocess, "run", return_value=offline) as send:
                notify.deliver(state, "host", "repo", ["bark"], "client")
                body = send.call_args.args[0][-1]
                self.assertTrue(body.strip())
                checks.expect("resticExitCode=11; error=Fatal: repository is locked" in body, "delivery")
                self.assertNotIn("fixture.invalid", body)
                self.assertNotIn("credential@", body)
            self.assertEqual(backup.read_record(state / "backup-pending.json")["id"], "first")
            def completed_while_sending(*_args, **_kwargs):
                backup.record_result(state, latest)
                return SimpleNamespace(stdout=json.dumps({"channels": [{"channel": "bark", "delivered": True}]}))
            with patch.object(notify.subprocess, "run", side_effect=completed_while_sending):
                notify.deliver(state, "host", "repo", ["bark"], "client")
            self.assertEqual(backup.read_record(state / "backup-pending.json")["id"], "latest")
            sent = []
            def delivered(command, **_kwargs):
                channel = command[command.index("--channel") + 1]
                sent.append((channel, command[-1]))
                return SimpleNamespace(stdout=json.dumps({"channels": [{"channel": channel, "delivered": True}]}))
            with patch.object(notify.subprocess, "run", side_effect=delivered):
                notify.deliver(state, "host", "repo", ["bark", "secondary"], "client")
                notify.deliver(state, "host", "repo", ["bark", "secondary"], "client")
            self.assertEqual([channel for channel, _ in sent], ["bark", "secondary"])
            for _, body in sent:
                self.assertTrue(body.strip())
                self.assertNotIn("fixture.invalid", body)
                self.assertNotIn("credential@", body)
                checks.expect("result=success" in body, "delivery")
            final = backup.read_record(state / "backup-notification.json")
            self.assertEqual(final["id"], "latest")
            self.assertEqual(final["deliveredChannels"], ["bark", "secondary"])


class SnapshotVerificationTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.binary = self.state / "fake-restic.py"
        self.snapshot = "a" * 64
        self.header = {"message_type": "snapshot", "id": self.snapshot}
        self.node = {"struct_type": "node", "path": "/private/document", "type": "file"}
        self.required = {"private/document": "file"}

    def script(self, body):
        self.binary.write_text(
            "#!/usr/bin/env python3\n"
            "import json, signal, sys\n"
            "from pathlib import Path\n"
            "assert sys.argv[1:] == ['ls', '--json', 'a' * 64]\n"
            + body
        )
        self.binary.chmod(0o755)

    def verify(self, recovery_lock=None):
        backup.verify_snapshot_nodes(self.binary, self.snapshot, self.required, self.state,
                                     recovery_lock=recovery_lock)

    def test_unverified_summaries_never_replace_success_or_reach_prune(self):
        source = self.state / "source"
        (source / "private").mkdir(parents=True)
        (source / "private/document").write_text("required")
        policy = {"host": "fixture", "roots": [{"path": "private", "required": True}],
                  "retention": ["--keep-last", "1"]}
        args = SimpleNamespace(state=self.state, source=source, restic=self.binary, run_state=None)
        previous = {"snapshot": "b" * 64, "time": 1}
        success = self.state / "backup-success.json"
        backup.atomic_json(success, previous)
        for items, failure in (
            ([self.node], "header"),
            ([self.header | {"id": "b" * 64}, self.node], "header"),
            ([self.header, self.node | {"path": "/unrelated"}], "missing 1 required"),
            ([self.header, self.node | {"type": "dir"}], "type mismatch"),
        ):
            self.script("sys.stdout.write(" + repr("\n".join(map(json.dumps, items))) + ")\n")
            with self.subTest(failure=failure), \
                    patch.object(backup, "restic", return_value={"snapshot_id": self.snapshot}) as command, \
                    self.assertRaisesRegex(RuntimeError, failure) as raised:
                backup.run_operation(args, policy, {}, "maintenance")
            command.assert_called_once()
            self.assertNotIn("private", str(raised.exception))
            self.assertEqual(backup.read_record(success), previous)
        for invalid in (None, 42, "a" * 8, "a" * 65, "A" * 64, "z" * 64):
            with self.subTest(snapshot=invalid), \
                    patch.object(backup, "restic", return_value={"snapshot_id": invalid}), \
                    patch.object(backup, "verify_snapshot_nodes") as verify, \
                    self.assertRaisesRegex(RuntimeError, "snapshot ID"):
                backup.run_operation(args, policy, {}, "backup")
            verify.assert_not_called()
            self.assertEqual(backup.read_record(success), previous)

    def test_large_header_and_listing_rotate_private_logs_and_check_the_last_node(self):
        self.script(
            "print(json.dumps({'struct_type': 'snapshot', 'id': sys.argv[3], 'paths': ['p' * 128] * 9000}))\n"
            "for i in range(16000):\n"
            "    print(json.dumps({'message_type': 'node', 'path': '/' + str(i) + 'x' * 200, 'type': 'file'}))\n"
            f"print(json.dumps({self.node!r}), end='')\n"
        )
        self.verify()
        for name in ("last-command.log", "last-command.log.1"):
            info = (self.state / name).stat()
            self.assertEqual(info.st_mode & 0o777, 0o600)
            self.assertLessEqual(info.st_size, 4 * 1024 * 1024)
        self.assertGreater((self.state / "last-command.log.1").stat().st_size, 1024 * 1024)
        self.assertEqual(self.required, {"private/document": "file"})

    def test_listing_lock_recovery_restarts_verification_once(self):
        self.script(
            "marker = Path(__file__).with_suffix('.attempt')\n"
            f"print(json.dumps({self.header!r}))\n"
            "if not marker.exists():\n"
            "    marker.touch()\n"
            f"    print(json.dumps({self.node!r}))\n"
            "    sys.exit(11)\n"
        )
        with patch.object(backup, "recover_locks") as recover:
            with self.assertRaisesRegex(RuntimeError, "missing 1 required"):
                self.verify("coordinator")
            recover.assert_called_once_with(self.binary, self.state, "coordinator")
        for code, lock, retries in ((11, None, 0), (11, "coordinator", 1), (1, "coordinator", 0)):
            self.script(f"print(json.dumps({self.header!r}))\nprint(json.dumps({self.node!r}))\nsys.exit({code})\n")
            with self.subTest(code=code, lock=lock), patch.object(backup, "recover_locks") as recover, \
                    self.assertRaises(backup.ResticError) as error:
                self.verify(lock)
            self.assertEqual(error.exception.code, code)
            self.assertEqual(recover.call_count, retries)

    def test_cancellation_terminates_and_drains_the_listing(self):
        self.script(
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(42))\n"
            "signal.alarm(5)\n"
            "print('ready', flush=True)\n"
            "signal.pause()\n"
        )
        read = os.read

        def cancel_when_ready(*args):
            block = read(*args)
            if b"ready" in block:
                backup.STOP_AT = backup.time.monotonic()
            return block

        with patch.object(backup, "STOP_AT", None), patch.object(os, "read", cancel_when_ready), \
                self.assertRaises(backup.Interrupted) as error:
            self.verify()
        self.assertEqual(error.exception.code, 42)


class RunnerReliabilityTest(unittest.TestCase):
    def test_backup_tolerates_exit_3_only_when_snapshot_summary_exists(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            (source / "document").write_text("important")
            (source / "transient.wal").write_text("ephemeral")
            state = root / "state"
            state.mkdir(mode=0o700)
            fake_restic = root / "fake-restic.py"
            mode_file = root / "mode"
            fake_restic.write_text(
                "#!/usr/bin/env python3\n"
                "import json, pathlib, sys\n"
                f"mode = pathlib.Path({str(mode_file)!r}).read_text().strip()\n"
                "if sys.argv[1:] == ['ls', '--json', 'a' * 64]:\n"
                "    print(json.dumps({'message_type': 'snapshot', 'id': sys.argv[3]}))\n"
                "    print(json.dumps({'message_type': 'node', 'path': '/document', 'type': 'file'}))\n"
                "    sys.exit(0)\n"
                "assert sys.argv[1] == 'backup'\n"
                "if mode == 'partial-with-snapshot':\n"
                f"    pathlib.Path({str(source / 'transient.wal')!r}).unlink(missing_ok=True)\n"
                "    print(json.dumps({'message_type': 'error', 'error': {'message': 'open transient.wal: no such file or directory'}}))\n"
                "    print(json.dumps({'message_type': 'summary', 'snapshot_id': 'a' * 64}))\n"
                "    sys.exit(3)\n"
                "if mode == 'unexplained-exit3-with-vanished-file':\n"
                f"    pathlib.Path({str(source / 'transient.wal')!r}).unlink(missing_ok=True)\n"
                "    print(json.dumps({'message_type': 'summary', 'snapshot_id': 'b' * 64}))\n"
                "    sys.exit(3)\n"
                "if mode == 'permission-denied-with-snapshot':\n"
                "    print(json.dumps({'message_type': 'error', 'error': {'message': 'open document: permission denied'}}))\n"
                "    print(json.dumps({'message_type': 'summary', 'snapshot_id': 'c' * 64}))\n"
                "    sys.exit(3)\n"
                "if mode == 'partial-without-snapshot':\n"
                "    print(json.dumps({'message_type': 'exit_error', 'message': 'vanished before snapshot'}))\n"
                "    sys.exit(3)\n"
                "print(json.dumps({'message_type': 'summary', 'snapshot_id': 'd' * 64}))\n"
                "sys.exit(1)\n"
            )
            fake_restic.chmod(0o755)
            policy = {"host": "fixture", "roots": [
                {"path": "document", "required": True},
                {"path": "transient.wal"},
            ]}
            args = SimpleNamespace(source=source, state=state, restic=str(fake_restic), run_state=None)

            mode_file.write_text("partial-with-snapshot")
            backup.run_operation(args, policy, {"host": "fixture"}, "backup")
            success = backup.read_record(state / "backup-success.json")
            self.assertEqual(success["snapshot"], "a" * 64)
            self.assertEqual(success["policyHash"], backup.policy_hash(policy))
            self.assertEqual(success["requiredNodes"], {"document": "file"})
            self.assertTrue(success["partialReadWarning"])
            result = backup.read_record(state / "backup-result.json")
            self.assertEqual(result["result"], "success")
            self.assertTrue(result["partialReadWarning"])

            for bad_mode, expected_code in (
                ("permission-denied-with-snapshot", 3),
                ("unexplained-exit3-with-vanished-file", 3),
                ("partial-without-snapshot", 3),
                ("fatal-with-summary", 1),
            ):
                (source / "transient.wal").write_text("ephemeral")
                mode_file.write_text(bad_mode)
                previous_success = (state / "backup-success.json").read_bytes()
                with self.assertRaises(backup.ResticError):
                    backup.run_operation(args, policy, {"host": "fixture"}, "backup")
                self.assertEqual((state / "backup-success.json").read_bytes(), previous_success)
                failed = backup.read_record(state / "backup-result.json")
                self.assertEqual(failed["result"], "failure")
                self.assertEqual(failed["resticExitCode"], expected_code)

    def test_vanished_required_content_blocks_backup_and_prune(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            state = root / "state"
            state.mkdir()
            keys = source / "keys"
            keys.mkdir(parents=True)
            (keys / "config").write_text("excluded")
            (source / "canary").write_text("recoverable")
            policy = {"host": "fixture", "roots": [
                {"path": "keys", "required": True, "includePaths": ["*.key"]},
                {"path": "canary", "required": True},
            ], "retention": ["--keep-last", "1"]}
            args = SimpleNamespace(source=source, state=state, restic="restic", run_state=None)
            previous = {"snapshot": "a" * 64, "time": 1}
            backup.atomic_json(state / "backup-success.json", previous)

            def vanish(_binary, arguments, *_args, **_kwargs):
                self.assertEqual(arguments[0], "backup")
                (keys / "host.key").unlink()
                raise backup.ResticError(3, "partial backup", {"snapshot_id": "b" * 64},
                                         ["open keys/host.key: no such file or directory"])

            for operation in ("backup", "maintenance"):
                (keys / "host.key").write_text("important")
                with self.subTest(operation=operation), patch.object(backup, "restic", side_effect=vanish) as command:
                    with self.assertRaises(backup.ResticError):
                        backup.run_operation(args, policy, {}, operation)
                    command.assert_called_once()
                    self.assertEqual(backup.read_record(state / "backup-success.json"), previous)
                    result = backup.read_record(state / f"{operation}-result.json")
                    self.assertEqual((result["result"], result["resticExitCode"]), ("failure", 3))

    def test_recovery_requires_a_stable_set_of_dead_local_owners_under_flock(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            host = backup.socket.gethostname()
            live_pid = os.getpid()
            btime = 2_000_000_000
            pre_boot_iso = datetime.fromtimestamp(btime - 120, tz=timezone.utc).isoformat().replace("+00:00", ".123456789Z")
            post_boot_iso = datetime.fromtimestamp(btime + 120, tz=timezone.utc).isoformat().replace("+00:00", ".123456789Z")
            local = {"hostname": host, "pid": live_pid, "time": post_boot_iso}
            old = local | {"time": pre_boot_iso}
            locks = {"a" * 64: old, "b" * 64: local}
            inspected = set()
            unlocked = []

            def fake_command(_binary, arguments, _state, **_kwargs):
                with (state / "lock").open("a") as other, self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if arguments[-2:] == ["list", "locks"]:
                    return "\n".join(locks).encode()
                if arguments[-3:-1] == ["cat", "lock"]:
                    inspected.add(arguments[-1])
                    return json.dumps(locks[arguments[-1]]).encode()
                self.assertEqual(arguments, ["unlock", "--remove-all"])
                self.assertEqual(inspected, set(locks))
                unlocked.append(True)

            with (state / "lock").open("a") as coordinator, \
                    patch.object(backup, "boot_time", return_value=btime), \
                    patch.object(backup, "process_comm", return_value="restic") as comm, \
                    patch.object(backup, "restic_command", side_effect=fake_command):
                with (state / "lock").open("a") as holder, self.assertRaises(BlockingIOError):
                    fcntl.flock(holder, fcntl.LOCK_EX)
                    backup.recover_locks("restic", state, coordinator)
                for owner in (local, old | {"hostname": "foreign"}, old | {"pid": 0}, {}):
                    locks["b" * 64] = owner
                    with self.subTest(owner=owner), self.assertRaises(RuntimeError):
                        backup.recover_locks("restic", state, coordinator)
                locks.clear()
                backup.recover_locks("restic", state, coordinator)
                self.assertFalse(unlocked)
                locks["a" * 64] = old
                with patch.object(backup, "restic_command", side_effect=[
                    b"a" * 64, json.dumps(old).encode(), b"a" * 64 + b"\n" + b"b" * 64,
                ]), self.assertRaisesRegex(RuntimeError, "changed"):
                    backup.recover_locks("restic", state, coordinator)
                inspected.clear()
                backup.recover_locks("restic", state, coordinator)
                comm.return_value = "python3"
                locks["b" * 64] = local
                inspected.clear()
                backup.recover_locks("restic", state, coordinator)
                self.assertEqual(len(unlocked), 2)


class NotificationConfigTest(unittest.TestCase):
    def test_apprise_yaml_variants_and_service_confinement(self):
        with tempfile.TemporaryDirectory() as temporary:
            channels = Path(temporary) / "channels.yaml"
            channels.write_text(
                "version: 1\n"
                "urls:\n"
                "  - https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=synthetic-wecom-key:\n"
                "    tag: wecom\n"
                "  - dingtalk://syntheticsecret@synthetictoken:\n"
                "      - tag: dingtalk\n"
                "  - feishu://synthetic-feishu-token:\n"
                "      tag: feishu\n"
                "  - barks://api.push.apple.com/synthetic:\n"
                "      - tag: bark-extra\n"
            )
            asset, config_yaml = notification_bootstrap.load_configuration(channels)
            instance = notification_bootstrap.build_apprise(asset, config_yaml)
            for tag in ("bark", "wecom", "dingtalk", "feishu", "bark-extra"):
                self.assertEqual(len(list(instance.find(tag=tag))), 1, tag)
            self.assertFalse(notification_bootstrap.URLBase.redirects)

            for invalid in (
                "urls:\n  - https://example.invalid/webhook\n",
                "urls:\n  - json://example.invalid/webhook\n",
                "urls:\n  - discord://12345/synthetic-token:\n      - tag: chat\n",
                "urls:\n  - wecombot://first:\n    feishu://second:\n",
                "urls:\n  - wecombot://${CALLER_TOKEN}:\n      - tag: wecom\n",
            ):
                channels.write_text(invalid)
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    notification_bootstrap.load_configuration(channels)


if __name__ == "__main__":
    checks.run_tests("policy")
