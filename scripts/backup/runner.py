#!/usr/bin/env python3
"""Select, back up and verify explicit paths with Restic.

Paths in the policy are relative to source. Selections and exclusions are root-relative shell
patterns (fnmatchcase: * also matches /), or exact component names per root.
Symlinks are saved as links, never traversed. Selection fails on unreadable
paths, required missing roots and mount boundaries.
"""
import argparse
from contextlib import ExitStack
from datetime import datetime
import fcntl
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import selectors
import socket
import stat
import signal
import subprocess
import sys
import tempfile
import time
import uuid


from state import (
    OPERATIONS, atomic_json, attempt, boot_id, read_record, record_result,
    record_start, safe_error, success_path,
)
from schedule import automatic_decision, recent, window_at, window_complete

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
    plan, _ = select_with_required(source, policy)
    return plan


def select_with_required(source, policy):
    source = source.resolve(strict=True)
    device = source.stat().st_dev
    selected = {}
    required_nodes = {}
    absent = []
    roots = [relative(rule["path"]) for rule in policy["roots"]]
    for index, root in enumerate(roots):
        if any(root == other or root in other.parents or other in root.parents for other in roots[index + 1:]):
            raise ValueError("backup roots must not overlap")

    content_count = 0

    def add(path, rule, node_type, size=0):
        nonlocal content_count
        key = path.relative_to(source).as_posix()
        selected[key] = size
        if rule.get("required", False):
            required_nodes[key] = node_type
        if node_type == "symlink" or size > 0:
            content_count += 1

    def visit(path, root, rule):
        check_interrupted()
        item = path.lstat()
        rel = path.relative_to(root).as_posix()
        names = rule.get("excludeNames", [])
        patterns = rule.get("excludePaths", [])
        included = not rule.get("includePaths") or any(
            fnmatch.fnmatchcase(rel, pattern) for pattern in rule["includePaths"]
        )
        if rel != "." and (path.name in names or any(fnmatch.fnmatchcase(rel, p) for p in patterns)):
            return
        if item.st_dev != device:
            raise ValueError("selected data crosses a filesystem boundary")
        if stat.S_ISDIR(item.st_mode):
            children = sorted(path.iterdir())
            if not children and included:
                add(path, rule, "dir")
            for child in children:
                visit(child, root, rule)
        elif included and stat.S_ISREG(item.st_mode):
            add(path, rule, "file", item.st_size)
        elif included and stat.S_ISLNK(item.st_mode):
            add(path, rule, "symlink")
        # Sockets, FIFOs and device nodes are runtime state, not backup content.

    for rule in policy["roots"]:
        name = relative(rule["path"])
        path = source.joinpath(*name.parts)
        # Ancestor symlinks must not lead out of the selected source tree.
        for parent in list(path.parents)[:-1]:
            if parent == source:
                break
            if parent.is_symlink():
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
    if not selected or not any(selected.values()):
        raise ValueError("refusing an empty backup selection")
    plan = {"paths": sorted(selected), "bytes": sum(selected.values()), "missingOptional": absent}
    return plan, required_nodes


def restic_command(binary, arguments, state, *, cwd=None, capture=False, log_name="last-command.log"):
    check_interrupted()
    process = subprocess.Popen([binary, *arguments], cwd=cwd,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return drain_restic(process, state / log_name, capture=capture)


def drain_restic(process, log, *, capture=False, listing_item=None):
    """Drain output through cancellation so Restic can release its remote lock."""
    summary = None
    item_errors = []
    tail = b""
    captured = bytearray()
    pending = bytearray()
    error = None
    deadline = None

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
        elif listing_item is not None:
            listing_item(item)
        elif item.get("message_type") == "summary":
            summary = item
        elif item.get("message_type") == "error":
            detail = item.get("error")
            item_errors.append(detail.get("message", "") if isinstance(detail, dict) else str(detail or ""))

    try:
        with selectors.DefaultSelector() as poll:
            poll.register(process.stdout, selectors.EVENT_READ)
            stream = log.open("ab" if listing_item is not None else "wb")
            try:
                log.chmod(0o600)
                while poll.get_map() or process.poll() is None:
                    if STOP_AT is not None and deadline is None:
                        deadline = STOP_AT + 25
                        if process.poll() is None:
                            process.terminate()
                    if deadline is not None and time.monotonic() >= deadline and process.poll() is None:
                        process.kill()
                    events = poll.select(timeout=0.1)
                    if not events:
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
                    if listing_item is None:
                        tail = (tail + block)[-8192:]
                    if capture:
                        captured.extend(block)
                        if len(captured) > 1024 * 1024:
                            raise RuntimeError("lock inspection output exceeds limit")
                    lines = block.split(b"\n")
                    pending.extend(lines[0])
                    if len(lines) > 1:
                        consume(pending)
                        for line in lines[1:-1]:
                            consume(line)
                        pending = bytearray(lines[-1])
                    # A listing's snapshot header can contain every selected path.
                    if listing_item is None:
                        del pending[:-65536]
                if pending:
                    consume(pending)
                code = process.wait()
            finally:
                stream.close()
        if STOP_AT is not None:
            raise Interrupted(code)
        if code:
            detail = "snapshot listing failed" if listing_item is not None else tail.decode(errors="replace")
            raise ResticError(code, error or detail, summary=summary, errors=item_errors)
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
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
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


def with_lock_recovery(binary, state, recovery_lock, command):
    try:
        return command()
    except ResticError as error:
        if error.code != 11 or recovery_lock is None:
            raise
        try:
            recover_locks(binary, state, recovery_lock)
        except Interrupted:
            raise
        except (OSError, ValueError, RuntimeError) as recovery:
            raise ResticError(11, f"{error.detail}; lock recovery: {safe_error(recovery)}") from recovery
    return command()


def restic(binary, arguments, state, *, cwd=None, recovery_lock=None):
    return with_lock_recovery(binary, state, recovery_lock,
                              lambda: restic_command(binary, arguments, state, cwd=cwd))


def require_snapshot_id(snapshot_id):
    if not isinstance(snapshot_id, str) or not re.fullmatch(r"[0-9a-f]{64}", snapshot_id):
        raise RuntimeError("Missing or invalid full Restic snapshot ID")
    return snapshot_id


def verify_snapshot_nodes(binary, snapshot_id, required_nodes, state, *, recovery_lock=None):
    require_snapshot_id(snapshot_id)

    def verify():
        check_interrupted()
        missing = set(required_nodes)
        header = False
        type_mismatch = False

        def inspect(item):
            nonlocal header, type_mismatch
            if item.get("message_type") == "snapshot" or item.get("struct_type") == "snapshot":
                header = item.get("id") == snapshot_id
            elif item.get("message_type") == "node" or item.get("struct_type") == "node":
                path = item.get("path", "")
                if not isinstance(path, str):
                    return
                name = path.lstrip("/")
                if name in required_nodes:
                    if item.get("type") != required_nodes[name]:
                        type_mismatch = True
                    else:
                        missing.discard(name)

        process = subprocess.Popen([binary, "ls", "--json", snapshot_id],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        drain_restic(process, state / "last-command.log", listing_item=inspect)
        if not header:
            raise RuntimeError("Missing or mismatched Restic snapshot header")
        if type_mismatch:
            raise RuntimeError("Restic snapshot has a required node type mismatch")
        if missing:
            count = len(missing)
            raise RuntimeError(f"Restic snapshot is missing {count} required node{'s' if count != 1 else ''}")

    with_lock_recovery(binary, state, recovery_lock, verify)


def transient_vanished_only(source, policy, paths, errors):
    if not errors or any("no such file or directory" not in message.lower() for message in errors):
        return False
    source = source.resolve(strict=True)
    try:
        select(source, policy)
    except (OSError, ValueError):
        return False
    for rel in paths:
        candidate = source.joinpath(*PurePosixPath(rel).parts)
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if stat.S_ISREG(info.st_mode):
            try:
                with candidate.open("rb"):
                    pass
            except FileNotFoundError:
                pass
            except OSError:
                return False
    return True


def backup(args, policy, metadata, common, command, *, recovery_lock=None):
    plan, required_nodes = select_with_required(args.source, policy)
    partial_warning = False
    with tempfile.NamedTemporaryFile(dir=args.state) as files:
        for name in plan["paths"]:
            files.write(os.fsencode(name) + b"\0")
        files.flush()
        # Stable host/tag grouping lets Restic select an existing parent
        # when the exact file list changes.
        try:
            summary = command(
                ["backup", "--json", "--host", policy["host"], *common, "--group-by", "host,tags", "--files-from-raw", files.name],
                cwd=args.source,
            )
        except ResticError as error:
            if (
                error.code == 3
                and isinstance(error.summary, dict)
                and error.summary.get("snapshot_id")
                and transient_vanished_only(args.source, policy, plan["paths"], error.errors)
            ):
                summary = error.summary
                partial_warning = True
            else:
                raise
    if not isinstance(summary, dict):
        raise RuntimeError("Restic completed without a backup summary")
    snapshot_id = require_snapshot_id(summary.get("snapshot_id"))
    verify_snapshot_nodes(args.restic, snapshot_id, required_nodes, args.state, recovery_lock=recovery_lock)
    success_record = metadata | {
        "time": int(time.time()),
        "snapshot": snapshot_id,
        "policyHash": policy_hash(policy),
        "requiredNodes": required_nodes,
        "files": len(plan["paths"]),
        "bytes": plan["bytes"],
        "missingOptional": plan["missingOptional"],
    }
    if partial_warning:
        success_record["partialReadWarning"] = True
    atomic_json(args.state / "backup-success.json", success_record)
    summary_event = {
        "operation": "backup",
        "files": len(plan["paths"]),
        "bytes": plan["bytes"],
        "missingOptionalCount": len(plan["missingOptional"]),
    }
    if partial_warning:
        summary_event["partialReadWarning"] = True
    print(json.dumps(summary_event))
    return partial_warning


def maintenance_snapshot(state, policy, record):
    saved = read_record(success_path(state, "backup"))
    if record.get("partialReadWarning") or saved.get("partialReadWarning"):
        raise RuntimeError("Refusing to prune after a partial backup")
    if saved.get("policyHash") != policy_hash(policy):
        raise RuntimeError("Refusing to prune without a backup matching the current policy")
    snapshot_id = require_snapshot_id(saved.get("snapshot"))
    required_nodes = saved.get("requiredNodes")
    if (
        not isinstance(required_nodes, dict)
        or any(not isinstance(name, str) or node_type not in ("file", "dir", "symlink")
               for name, node_type in required_nodes.items())
        or (not required_nodes and any(rule.get("required", False) for rule in policy.get("roots", [])))
    ):
        raise RuntimeError("Refusing to prune with missing or invalid required nodes")
    return snapshot_id, required_nodes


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
        common = ["--tag", "site:" + policy["host"]]
        check_flags = ["--with-cache"] if policy.get("checkWithCache", False) else []
        if operation == "backup" or (operation == "maintenance" and not reuse_backup):
            phase("selection-and-backup")
            if backup(args, policy, metadata, common, command, recovery_lock=recovery_lock):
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
                command(["restore", "latest", *common, "--host", policy["host"],
                         "--target", target, "--include", "/" + str(name), "--verify"])
                restored = Path(target).joinpath(*name.parts)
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
                snapshot_id, required_nodes = maintenance_snapshot(args.state, policy, record)
                if reuse_backup:
                    verify_snapshot_nodes(args.restic, snapshot_id, required_nodes, args.state,
                                          recovery_lock=recovery_lock)
                    # Listing a large snapshot can outlast the maintenance window.
                    window = window_at(policy["schedule"], time.time(), offset)
                    if not window or window["id"] != metadata["window"] or not window["maintenance"] or not on_ac_power():
                        record.update(result="skipped", reason="awaiting maintenance window and AC power")
                        return
                phase("forget-and-prune")
            command(["forget", *( ["--prune"] if operation == "maintenance" else ["--dry-run"] ),
                     *common, "--host", policy["host"], "--group-by", "host,tags", *policy["retention"]])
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
        completed = False
        if needs_backup:
            run_operation(args, policy, metadata, "backup", coordinator=stream)
            completed = True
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
