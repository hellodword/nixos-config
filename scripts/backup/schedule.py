"""Automatic execution windows and due times; no repository or power queries."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from state import OPERATIONS, attempt, boot_id, failed_since, read_record, success_path, window_counts


def bounds(window, day, zone, offset):
    start, end = (datetime.combine(day, datetime.strptime(window[key], "%H:%M").time(), zone)
                  for key in ("start", "end"))
    start += timedelta(minutes=offset)
    if start >= end:
        raise ValueError("backup window must extend beyond its start offset")
    return start, end


def window_at(schedule, now, offset=0):
    local = datetime.fromtimestamp(now, ZoneInfo(schedule["timeZone"]))
    # A backup-only window can entirely contain a maintenance window.
    for window in sorted(schedule["windows"], key=lambda item: not item["maintenance"]):
        start, end = bounds(window, local.date(), local.tzinfo, offset)
        if start <= local < end:
            return window | {"id": f"{local.date()}:{window['start']}:{window['end']}",
                             "startAt": start.timestamp(), "endAt": end.timestamp()}
    return None


def window_complete(state, previous, window):
    timestamp = previous.get("time")
    if not isinstance(timestamp, (int, float)):
        return False
    # A nested maintenance backup also satisfies the enclosing backup-only window.
    if previous.get("window") != window["id"]:
        if window["maintenance"] or not window["startAt"] <= timestamp < window["endAt"]:
            return False
    return not failed_since(state, "backup", timestamp)


def recent(state, operation, policy, now):
    previous = read_record(success_path(state, operation))
    interval = policy.get("minimumIntervalSeconds", {}).get(operation, 0)
    return (isinstance(previous.get("time"), (int, float))
            and 0 <= now - previous["time"] < interval)


def next_window(schedule, earliest, offset, *, heavy=False):
    zone = ZoneInfo(schedule["timeZone"])
    local = datetime.fromtimestamp(earliest, zone)
    windows = [w for w in schedule["windows"] if not heavy or w["maintenance"]]
    for days in range(3):
        day = local.date() + timedelta(days=days)
        candidates = []
        for window in windows:
            start, end = bounds(window, day, zone, offset)
            when = max(earliest, start.timestamp())
            if when < end.timestamp():
                candidates.append(when)
        if candidates:
            return int(min(candidates))
    return None


def automatic_decision(state, operation, policy, now, offset=0):
    """Earliest policy-eligible time, without querying the repository or power state."""
    automatic = policy.get("automatic", {})
    if not automatic.get("enable", True):
        return {"nextEligibleAt": None, "reason": "automatic execution disabled"}
    schedule = policy.get("schedule")
    if not schedule:
        return {"nextEligibleAt": None, "reason": "no automatic windows"}
    heavy = operation != "backup"
    constraints = [(int(now), "ready")]
    previous = read_record(success_path(state, operation))
    if isinstance(previous.get("time"), (int, float)):
        constraints.append((previous["time"] + policy.get("minimumIntervalSeconds", {}).get(operation, 0), "recent successful run"))
    last = attempt(state, operation)
    boot = boot_id()
    if last.get("result") == "failure" or (
        last.get("result") in ("interrupted", "running") and last.get("bootId") == boot
    ):
        retry = automatic.get("retryIntervalSeconds", {}).get(operation, 900 if not heavy else 86400)
        constraints.append((last.get("finished", last["started"]) + retry, "retry interval"))
    if heavy:
        starts = [record["started"] for op in OPERATIONS[1:]
                  if (record := attempt(state, op)).get("bootId") == boot and record["result"] != "skipped"]
        if starts:
            constraints.append((max(starts) + automatic.get("heavySpacingSeconds", 0), "heavy operation spacing"))
    else:
        window = window_at(schedule, now, offset)
        if window:
            maximum = automatic.get("backupAttemptsPerWindow")
            reason = None
            if window_complete(state, previous, window):
                reason = "backup already completed in this window"
            elif maximum is not None and window_counts(state, window["id"]).get(window["id"], 0) >= maximum:
                reason = "backup attempt limit for this window"
            if reason:
                next_start = window["endAt"]
                if not window["maintenance"]:
                    maintenance = next_window(schedule, now, offset, heavy=True)
                    if maintenance is not None:
                        next_start = min(next_start, maintenance)
                constraints.append((next_start, reason))
    earliest, reason = max(constraints, key=lambda item: item[0])
    eligible = next_window(schedule, earliest, offset, heavy=heavy)
    if earliest == int(now) and eligible != int(now):
        reason = "outside maintenance window" if heavy else "outside backup window"
    return {"nextEligibleAt": eligible, "reason": reason}
