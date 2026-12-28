"""Back up explicit relative paths with Restic, preserving symlinks without traversing them."""
import argparse
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import selectors
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, suppress
from datetime import datetime
from pathlib import Path, PurePosixPath

from schedule import automatic_decision, recent, window_at, window_complete
from state import (
    OPERATIONS,
    atomic_json,
    attempt,
    boot_id,
    read_record,
    record_result,
    record_start,
    safe_error,
    success_path,
)

POLICY_HASH_VERSION = 1
STOP_AT = None


class Interrupted(Exception):
    def __init__(self, code=None):
        self.code = code


class ResticError(RuntimeError):
    def __init__(self, code, detail, summary=None, errors=()):
        self.code = code
        self.detail = safe_error(detail)
        self.summary = summary
        self.errors = tuple(errors)
        super().__init__(f"Restic failed (exit {code}): {self.detail}")


def check_interrupted():
    if STOP_AT is not None:
        raise Interrupted()


def relative(value):
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or str(path) != value:
        raise ValueError("policy paths must be canonical, nonempty relative paths")
    return path


def policy_hash(policy):
    selection = {
        "version": POLICY_HASH_VERSION,
        "host": policy["host"],
        "roots": [{
            "path": str(relative(rule["path"])),
            "required": bool(rule.get("required", False)),
            "includePaths": list(rule.get("includePaths", [])),
            "excludeNames": list(rule.get("excludeNames", [])),
            "excludePaths": list(rule.get("excludePaths", [])),
        } for rule in policy.get("roots", [])],
    }
    canonical = json.dumps(selection, sort_keys=True, separators=(",", ":")).encode()
    return f"v{POLICY_HASH_VERSION}:" + hashlib.sha256(canonical).hexdigest()


def select(source, policy):
    source = source.resolve(strict=True)
    device = source.stat().st_dev
    selected = {}
    absent = []
    roots = [relative(rule["path"]) for rule in policy["roots"]]
    for index, root in enumerate(roots):
        if any(root == other or root in other.parents or other in root.parents for other in roots[index + 1:]):
            raise ValueError("backup roots must not overlap")

    content_count = 0

    def visit(path, root, rule):
        nonlocal content_count
        check_interrupted()
        item = path.lstat()
        rel = path.relative_to(root).as_posix()
        if rel != "." and (path.name in rule.get("excludeNames", []) or any(
                fnmatch.fnmatchcase(rel, pattern) for pattern in rule.get("excludePaths", []))):
            return
        if item.st_dev != device:
            raise ValueError("selected data crosses a filesystem boundary")
        if stat.S_ISDIR(item.st_mode):
            children = sorted(path.iterdir())
            for child in children:
                visit(child, root, rule)
            if children:
                return
        elif not (stat.S_ISREG(item.st_mode) or stat.S_ISLNK(item.st_mode)):
            return
        patterns = rule.get("includePaths")
        if not patterns or any(fnmatch.fnmatchcase(rel, pattern) for pattern in patterns):
            size = item.st_size if stat.S_ISREG(item.st_mode) else 0
            selected[path.relative_to(source).as_posix()] = size
            if size > 0 or stat.S_ISLNK(item.st_mode):
                content_count += 1

    for name, rule in zip(roots, policy["roots"], strict=True):
        path = source / name
        if any((source / parent).is_symlink() for parent in name.parents):
            raise ValueError("backup root has a symlink ancestor")
        try:
            path.lstat()
        except FileNotFoundError:
            if rule.get("required", False):
                raise ValueError("required backup root is missing: " + str(path))
            absent.append(str(name))
            continue
        before = content_count
        visit(path, path, rule)
        if rule.get("required", False) and content_count == before:
            raise ValueError("required backup root selected no non-empty content: " + str(path))
    if not any(selected.values()):
        raise ValueError("refusing an empty backup selection")
    return {"paths": sorted(selected), "bytes": sum(selected.values()), "missingOptional": absent}


def restic_command(binary, arguments, state, *, cwd=None, capture=False, log_name="last-command.log"):
    check_interrupted()
    process = subprocess.Popen([binary, *arguments], cwd=cwd,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return drain_restic(process, state / log_name, capture=capture)


def drain_restic(process, log, *, capture=False):
    """Drain output through cancellation so Restic can release its remote lock."""
    summary = error = deadline = None
    tail = pending = b""
    item_errors = []
    captured = bytearray()

    def consume(line):
        nonlocal summary, error
        try:
            item = json.loads(line)
        except ValueError:
            return
        if not isinstance(item, dict):
            return
        if item.get("message_type") == "exit_error":
            error = item.get("message", "")
        elif item.get("message_type") == "summary":
            summary = item
        elif item.get("message_type") == "error":
            detail = item.get("error")
            item_errors.append(detail.get("message", "") if isinstance(detail, dict) else str(detail or ""))

    try:
        with selectors.DefaultSelector() as poll:
            poll.register(process.stdout, selectors.EVENT_READ)
            stream = log.open("wb")
            try:
                log.chmod(0o600)
                while poll.get_map() or process.poll() is None:
                    if STOP_AT is not None and deadline is None:
                        deadline = STOP_AT + 25
                        if process.poll() is None:
                            process.terminate()
                    if deadline is not None and time.monotonic() >= deadline and process.poll() is None:
                        process.kill()
                    if not poll.select(timeout=0.1):
                        continue
                    block = os.read(process.stdout.fileno(), 65536)
                    if not block:
                        poll.unregister(process.stdout)
                        continue
                    if stream.tell() + len(block) > 4 * 1024 * 1024:
                        stream.close()
                        log.replace(log.with_name(log.name + ".1"))
                        stream = log.open("wb")
                        log.chmod(0o600)
                    stream.write(block)
                    stream.flush()
                    tail = (tail + block)[-8192:]
                    if capture:
                        captured.extend(block)
                        if len(captured) > 1024 * 1024:
                            raise RuntimeError("lock inspection output exceeds limit")
                    *lines, pending = (pending + block).split(b"\n")
                    for line in lines:
                        consume(line)
                    pending = pending[-65536:]
                if pending:
                    consume(pending)
                code = process.wait()
            finally:
                stream.close()
        if STOP_AT is not None:
            raise Interrupted(code)
        if code:
            raise ResticError(code, error or tail.decode(errors="replace"), summary=summary, errors=item_errors)
        return bytes(captured) if capture else summary
    finally:
        process.stdout.close()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=25)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def boot_time():
    try:
        lines = Path("/proc/stat").read_text().splitlines()
        return next((int(line.split()[1]) for line in lines if line.startswith("btime ")), None)
    except (OSError, ValueError, IndexError):
        return None


def process_comm(pid):
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except FileNotFoundError:
        return None
    except OSError:
        return ""


def lock_created_before_boot(lock, btime):
    raw_time = lock.get("time")
    if not isinstance(raw_time, str) or btime is None:
        return False
    normalized = re.sub(r"\.(\d{6})\d+", r".\1", raw_time)
    try:
        created = datetime.fromisoformat(normalized).timestamp()
    except ValueError:
        return False
    return created < btime


def recover_locks(binary, state, coordinator):
    """Only an explicitly single-host repository may remove proven dead local locks."""
    if not os.path.samefile(coordinator.fileno(), state / "lock"):
        raise RuntimeError("invalid repository coordinator lock")
    fcntl.flock(coordinator, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def inspect(arguments):
        return restic_command(binary, ["--no-lock", "--quiet", *arguments], state,
                              capture=True, log_name="lock-recovery.log")

    def lock_ids():
        return set(inspect(["list", "locks"]).decode().splitlines())

    ids = lock_ids()
    if not ids:
        return
    if any(not re.fullmatch(r"[0-9a-f]{64}", identity) for identity in ids):
        raise RuntimeError("cannot inspect repository locks")
    hostname = socket.gethostname()
    btime = boot_time()
    for identity in ids:
        lock = json.loads(inspect(["cat", "lock", identity]))
        pid = lock.get("pid") if isinstance(lock, dict) else None
        if type(pid) is not int or not 0 < pid < 2**31 or lock.get("hostname") != hostname:
            raise RuntimeError("repository lock owner cannot be verified locally")
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            pass
        if lock_created_before_boot(lock, btime):
            continue
        comm = process_comm(pid)
        if comm is None or (comm and comm not in ("restic", ".restic-wrapped")):
            continue
        raise RuntimeError("repository lock may belong to a live process")
    if lock_ids() != ids:
        raise RuntimeError("repository locks changed during inspection")
    # Restic's stale-lock probe sends SIGHUP to potentially recycled PIDs.
    restic_command(binary, ["unlock", "--remove-all"], state, log_name="lock-recovery.log")


def restic(binary, arguments, state, *, cwd=None, recovery_lock=None):
    try:
        return restic_command(binary, arguments, state, cwd=cwd)
    except ResticError as error:
        if error.code != 11 or recovery_lock is None:
            raise
        try:
            recover_locks(binary, state, recovery_lock)
        except (OSError, ValueError, RuntimeError) as recovery:
            raise ResticError(11, f"{error.detail}; lock recovery: {safe_error(recovery)}") from recovery
    return restic_command(binary, arguments, state, cwd=cwd)


def require_snapshot_id(snapshot_id):
    if not isinstance(snapshot_id, str) or not re.fullmatch(r"[0-9a-f]{64}", snapshot_id):
        raise RuntimeError("Missing or invalid full Restic snapshot ID")
    return snapshot_id


def transient_vanished_only(source, policy, paths, errors):
    if not errors or any("no such file or directory" not in message.lower() for message in errors):
        return False
    source = source.resolve(strict=True)
    try:
        select(source, policy)
        for rel in paths:
            candidate = source / rel
            with suppress(FileNotFoundError):
                if stat.S_ISREG(candidate.lstat().st_mode):
                    with candidate.open("rb"):
                        pass
    except (OSError, ValueError):
        return False
    return True


def backup(args, policy, metadata, common, command):
    plan = select(args.source, policy)
    details = {"files": len(plan["paths"]), "bytes": plan["bytes"]}
    with tempfile.NamedTemporaryFile(dir=args.state) as files:
        for name in plan["paths"]:
            files.write(os.fsencode(name) + b"\0")
        files.flush()
        try:
            summary = command(["backup", "--json", *common, "--group-by", "host,tags",
                               "--files-from-raw", files.name], cwd=args.source)
        except ResticError as error:
            if (error.code != 3 or not isinstance(error.summary, dict) or not error.summary.get("snapshot_id")
                    or not transient_vanished_only(args.source, policy, plan["paths"], error.errors)):
                raise
            summary = error.summary
            details["partialReadWarning"] = True
    if summary is None:
        raise RuntimeError("Restic completed without a backup summary")
    snapshot_id = require_snapshot_id(summary.get("snapshot_id"))
    atomic_json(success_path(args.state, "backup"), metadata | details | {
        "time": int(time.time()), "snapshot": snapshot_id,
        "policyHash": policy_hash(policy), "missingOptional": plan["missingOptional"],
    })
    print(json.dumps(details | {"operation": "backup", "missingOptionalCount": len(plan["missingOptional"])}))
    return details.get("partialReadWarning", False)


def maintenance_snapshot(state, policy, record):
    saved = read_record(success_path(state, "backup"))
    if record.get("partialReadWarning") or saved.get("partialReadWarning"):
        raise RuntimeError("Refusing to prune after a partial backup")
    if saved.get("policyHash") != policy_hash(policy):
        raise RuntimeError("Refusing to prune without a backup matching the current policy")
    return require_snapshot_id(saved.get("snapshot"))


def on_ac_power():
    # systemd-ac-power also handles desktops with no battery or power supplies.
    return subprocess.run(["systemd-ac-power"], timeout=5, check=False).returncode == 0


def new_attempt(operation):
    return {"id": uuid.uuid4().hex, "operation": operation, "bootId": boot_id(),
            "started": int(time.time()), "startedMonotonicNs": time.monotonic_ns()}


def run_operation(args, policy, metadata, operation, *, reuse_backup=False, coordinator=None):
    check_interrupted()
    record = metadata | new_attempt(operation) | {"result": "running", "phase": operation}
    recovery_lock = coordinator if policy.get("recoverStaleLocks") else None

    def phase(name):
        check_interrupted()
        record["phase"] = name
        atomic_json(args.state / "current.json", record)
        if args.run_state:
            atomic_json(args.run_state, record)

    def command(arguments, *, cwd=None):
        return restic(args.restic, arguments, args.state, cwd=cwd, recovery_lock=recovery_lock)

    try:
        record_start(args.state, record)
        if args.run_state:
            atomic_json(args.run_state, record)
        common = ["--host", policy["host"], "--tag", "site:" + policy["host"]]
        check_flags = ["--with-cache"] if policy.get("checkWithCache", False) else []
        if operation == "backup" or (operation == "maintenance" and not reuse_backup):
            phase("selection-and-backup")
            if backup(args, policy, metadata, common, command):
                record["partialReadWarning"] = True
        if operation == "check":
            parts = policy.get("checkPartitions", 12)
            old = read_record(success_path(args.state, operation))
            part = old.get("nextPartition", 1) if old.get("partitions") == parts else 1
            command(["check", *check_flags, f"--read-data-subset={part}/{parts}"])
            atomic_json(success_path(args.state, operation), metadata | {
                "time": int(time.time()), "partitions": parts, "checkedPartition": part,
                "nextPartition": part % parts + 1})
        elif operation == "restore-test":
            canary = policy["canary"]
            name = relative(canary["path"])
            with tempfile.TemporaryDirectory(dir=args.state, prefix="restore-") as target:
                command(["restore", "latest", *common,
                         "--target", target, "--include", "/" + str(name), "--verify"])
                restored = Path(target) / name
                if restored.is_symlink() or hashlib.sha256(restored.read_bytes()).hexdigest() != canary["sha256"]:
                    raise RuntimeError("restored canary does not match expected contents")
            atomic_json(success_path(args.state, operation), metadata | {"time": int(time.time())})
        elif operation in ("retention-plan", "maintenance"):
            if operation == "maintenance":
                if reuse_backup:
                    offset = policy.get("schedule", {}).get("offsetMinutes", 0)
                    window = window_at(policy["schedule"], time.time(), offset)
                    if not window or window["id"] != metadata["window"] or not window["maintenance"] or not on_ac_power():
                        record.update(result="skipped", reason="awaiting maintenance window and AC power")
                        return
                phase("verify-backup")
                maintenance_snapshot(args.state, policy, record)
                phase("forget-and-prune")
            command(["forget", "--prune" if operation == "maintenance" else "--dry-run",
                     *common, "--group-by", "host,tags", *policy["retention"]])
            if operation == "maintenance":
                phase("check-after-prune")
                command(["check", *check_flags])
                atomic_json(success_path(args.state, operation), metadata | {"time": int(time.time())})
        record["result"] = "success"
    except (Interrupted, KeyboardInterrupt) as error:
        record["result"] = "interrupted"
        if getattr(error, "code", None) is not None:
            record["resticExitCode"] = error.code
        raise
    except Exception as error:
        record["result"] = "failure"
        record["error"] = safe_error(error)
        if isinstance(error, ResticError):
            record["resticExitCode"] = error.code
        raise
    finally:
        record["finished"] = int(time.time())
        if operation in OPERATIONS:
            record_result(args.state, record)
        atomic_json(args.state / "current.json", record)
        if args.run_state:
            atomic_json(args.run_state, record)
        print(json.dumps(record), flush=True)


def execute(args):
    check_interrupted()
    if args.operation == "plan":
        policy = json.loads(args.policy.read_text())
        print(json.dumps(select(args.source, policy), ensure_ascii=True, indent=2))
        return
    automatic = args.operation == "automatic"
    setup = new_attempt("backup" if automatic else args.operation) | {"phase": "setup", "result": "starting"}
    with ExitStack() as stack:
        try:
            if args.run_state:
                atomic_json(args.run_state, setup)
            args.state.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock = os.open(args.state / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            stream = stack.enter_context(os.fdopen(lock, "w"))
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "repository busy"
            policy = json.loads(args.policy.read_text())
            metadata = {"host": policy["host"]}
            schedule = policy.get("schedule", {})
            offset = schedule.get("offsetMinutes", 0)
            now = time.time()
            window = window_at(schedule, now, offset) if schedule else None
            if window:
                metadata["window"] = window["id"]
            if automatic:
                if not policy.get("automatic", {}).get("enable", True):
                    return "automatic execution disabled"
                if window is None:
                    return "outside backup window"
                previous = read_record(success_path(args.state, "backup"))
                needs_backup = not window_complete(args.state, previous, window)
                if needs_backup:
                    decision = automatic_decision(args.state, "backup", policy, now, offset)
                    if decision["nextEligibleAt"] is None or decision["nextEligibleAt"] > now:
                        return decision["reason"]
            elif not args.force and recent(args.state, args.operation, policy, now):
                return "recent successful run"
        except Exception as error:
            setup.update(result="failure", finished=int(time.time()), error=safe_error(error))
            if setup["operation"] in OPERATIONS:
                record_result(args.state, setup)
            if args.run_state:
                atomic_json(args.run_state, setup)
            raise
        if not automatic:
            run_operation(args, policy, metadata, args.operation, coordinator=stream)
            return
        completed = needs_backup
        if needs_backup:
            run_operation(args, policy, metadata, "backup", coordinator=stream)
        order = sorted(OPERATIONS[1:], key=lambda op: attempt(args.state, op).get("started", 0))
        for operation in order:
            check_interrupted()
            now = time.time()
            current = window_at(schedule, now, offset)
            if not current or current["id"] != window["id"] or not current["maintenance"] or not on_ac_power():
                break
            decision = automatic_decision(args.state, operation, policy, now, offset)
            if decision["nextEligibleAt"] is None or decision["nextEligibleAt"] > now:
                continue
            run_operation(args, policy, metadata, operation, reuse_backup=True, coordinator=stream)
            completed = True
        if not completed:
            return "window work already completed or awaiting maintenance conditions"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["plan", "automatic", *OPERATIONS, "retention-plan"])
    parser.add_argument("--policy", required=True, type=Path)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--restic", default="restic")
    parser.add_argument("--force", action="store_true", help="ignore the manual operation's minimum interval; automatic policy and locks still apply")
    parser.add_argument("--run-state", type=Path, help="systemd runtime marker for completed or skipped work")
    args = parser.parse_args()
    os.umask(0o077)
    def interrupted(_signum, _frame):
        global STOP_AT
        if STOP_AT is None:
            STOP_AT = time.monotonic()
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        outcome = execute(args)
        if outcome:
            record = {"operation": args.operation, "result": "skipped", "reason": outcome,
                      "bootId": boot_id(), "finished": int(time.time())}
            if args.run_state:
                atomic_json(args.run_state, record)
            record_result(args.state, record)
            print(json.dumps(record))
    except (Interrupted, KeyboardInterrupt):
        print("Backup operation interrupted", file=sys.stderr)
        return 130
    except (OSError, ValueError, KeyError, StopIteration, RuntimeError, subprocess.SubprocessError) as error:
        print("Backup operation failed: " + safe_error(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
