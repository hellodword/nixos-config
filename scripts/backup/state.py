"""Persistent backup records shared by execution, health and notification delivery."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile

OPERATIONS = ("backup", "check", "restore-test", "maintenance")


def safe_error(message):
    """Bound public diagnostics; URLs, paths and credential values stay private."""
    text = str(message)
    for name, value in os.environ.items():
        if value and re.search(r"PASSWORD|TOKEN|SECRET|ACCESS_KEY|CREDENTIAL|AUTH", name, re.I):
            text = text.replace(value, "[credential]")
    text = re.sub(r"(?:[a-z][a-z0-9+.-]*://|(?:s3|b2|rest|sftp):)[^\s\"'<>]+", "[repository]", text, flags=re.I)
    text = re.sub(r"(?i)\b(password|token|secret|authorization|access[_-]?key)(\s*[=:]\s*)\S+", r"\1\2[credential]", text)
    text = re.sub(r"(?<!\w)/(?:[^\s\"'<>]+)", "[path]", text)
    text = re.sub(r'[\x00-\x1f\x7f-\x9f]', ' ', text)
    return " ".join(text.split())[:512] or "see protected command log"


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


@contextmanager
def state_lock(state):
    # The coordinator holds a separate lock across repository I/O.
    with (state / "state.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def atomic_json(path, value, *, mode=None):
    if path.name == "current.json":
        # ExecStopPost may publish a phase completion after another job starts.
        with state_lock(path.parent):
            current = read_record(path)
            if not current or (current.get("id") == value.get("id") and current.get("result") == "running"):
                _write_json(path, value, mode=mode)
        return
    _write_json(path, value, mode=mode)


def _write_json(path, value, *, mode=None):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            if mode is not None:
                os.fchmod(stream.fileno(), mode)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def read_record(path):
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def success_path(state, operation):
    return state / (("restore" if operation == "restore-test" else operation) + "-success.json")


def read_attempt(path):
    record = read_record(path)
    if record.get("result") == "running" and record.get("bootId") != boot_id():
        record["result"] = "interrupted"
    return record


def attempt(state, operation):
    record = read_attempt(state / f"{operation}-attempt.json")
    return record if isinstance(record.get("started"), (int, float)) else {}


def last_failure(state, operation):
    """Terminal outcomes survive ongoing, skipped and interrupted attempts."""
    terminal = read_record(state / "state.json").get(operation)
    if terminal is None:
        terminal = attempt(state, operation)
        if terminal.get("result") not in ("success", "failure"):
            terminal = read_record(state / f"{operation}-result.json")
    if terminal.get("result") == "failure":
        return terminal
    return {}


def failed_since(state, operation, timestamp):
    failure = last_failure(state, operation)
    return bool(failure) and (timestamp is None or failure.get("finished", 0) >= timestamp)


def window_counts(state, window):
    # Overlapping windows can become active more than once on the same local day.
    recorded = read_record(state / "backup-window.json")
    previous = recorded.get("window")
    if not previous or previous.partition(":")[0] != window.partition(":")[0]:
        return {}
    return recorded.get("counts", {previous: recorded.get("count", 0)})


def record_start(state, record):
    operation = record["operation"]
    with state_lock(state):
        terminal = read_record(state / "state.json")
        if operation not in terminal and (failure := last_failure(state, operation)):
            terminal[operation] = failure
            atomic_json(state / "state.json", terminal)
        if operation == "backup" and "window" in record:
            window = record["window"]
            counts = window_counts(state, window)
            counts[window] = counts.get(window, 0) + 1
            atomic_json(state / "backup-window.json", {
                "host": record["host"], "bootId": record["bootId"],
                "window": window, "count": counts[window], "counts": counts,
            })
        if operation in OPERATIONS:
            atomic_json(state / f"{operation}-attempt.json", record)
        _write_json(state / "current.json", record)


def can_finish(latest, record):
    if not latest:
        return True
    if latest.get("id") == record.get("id"):
        return latest.get("result") == "running"
    # Setup can fail before admission to the coordinator.
    if record.get("phase") != "setup" or record.get("bootId") != boot_id():
        return False
    return (latest.get("bootId") != record["bootId"]
            or latest.get("startedMonotonicNs", 0) < record["startedMonotonicNs"])


def record_result(state, record):
    operation = record["operation"]
    with state_lock(state):
        if operation in OPERATIONS and ("started" in record or record["result"] != "skipped"):
            if not can_finish(attempt(state, operation), record):
                return
            if "started" in record:
                atomic_json(state / f"{operation}-attempt.json", record)
        if record["result"] in ("success", "failure"):
            terminal = read_record(state / "state.json")
            terminal[operation] = record
            if (operation == "maintenance" and record.get("phase") == "selection-and-backup"
                    and read_record(state / "current.json").get("id") == record["id"]):
                terminal["backup"] = record | {"operation": "backup"}
            atomic_json(state / "state.json", terminal)
        atomic_json(state / f"{operation}-result.json", record)
        if record["result"] == "skipped":
            return
        # Delivery acknowledges only the same event it read.
        with (state / "notifications.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            atomic_json(state / f"{operation}-pending.json", record | {"deliveredChannels": []})
