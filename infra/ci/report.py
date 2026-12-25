#!/usr/bin/env python3
"""Record CI timings and host/cgroup resources, verify manifest results, and render summaries."""

from collections import defaultdict
from datetime import datetime, timezone
import fcntl
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time


SOURCE_LABELS = {
    "executed": "executed",
    "local reuse": "local reuse",
    "concurrent reuse": "concurrent reuse",
    "cache restored": "cache restored",
    "skipped": "skipped",
    "failed": "failed",
}
ATTEMPT_EVENTS = {"build-start", "target", "build", "evidence-error", "evidence-missing"}


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record(state, event, filename="timings.jsonl"):
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    with (state / filename).open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.write(json.dumps(event) + "\n")
        stream.flush()


def cgroup_path(pid):
    if pid is None or pid <= 0:
        return None
    proc_cgroup = Path(f"/proc/{pid}/cgroup")
    if not proc_cgroup.exists():
        return None
    for line in proc_cgroup.read_text().splitlines():
        if line.startswith("0::"):
            candidate = Path("/sys/fs/cgroup") / line.split(":", 2)[2].lstrip("/")
            return candidate if candidate.exists() else None
    return None


def resource_sample(state, cgroup=None, previous_cpu=None):
    state = Path(state)
    memory = {
        line.split()[0].rstrip(":"): int(line.split()[1]) * 1024
        for line in Path("/proc/meminfo").read_text().splitlines()
        if len(line.split()) == 3
    }
    cpu = [int(value) for value in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
    total, idle = sum(cpu), cpu[3] + cpu[4]
    state.mkdir(parents=True, exist_ok=True)
    event = {
        "time": utc_now(),
        "memoryTotal": memory["MemTotal"],
        "memoryAvailable": memory["MemAvailable"],
        "swapTotal": memory["SwapTotal"],
        "swapUsed": memory["SwapTotal"] - memory["SwapFree"],
        "diskFree": shutil.disk_usage(state).free,
    }
    if previous_cpu and total > previous_cpu[0]:
        event["cpuPercent"] = 100 * (1 - (idle - previous_cpu[1]) / (total - previous_cpu[0]))
    if cgroup is not None:
        for filename, key in (
            ("memory.current", "containerMemory"),
            ("memory.peak", "containerMemoryPeak"),
            ("memory.swap.current", "containerSwap"),
        ):
            path = cgroup / filename
            if path.exists():
                try:
                    event[key] = int(path.read_text().strip())
                except ValueError:
                    pass
        path = cgroup / "memory.events"
        if path.exists():
            event["memoryEvents"] = {
                key: int(value)
                for key, value in (line.split() for line in path.read_text().splitlines() if len(line.split()) == 2)
            }
    record(state, event, "resources.jsonl")
    return total, idle


def monitor(state, pid=None):
    state = Path(state)
    cgroup = cgroup_path(pid)
    previous = None
    while True:
        previous = resource_sample(state, cgroup, previous)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if (state / "monitor.stop").exists():
                return
            time.sleep(1)


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate fields in upgrade evidence")
    return fields


def read_records(path, *, complete=False):
    path = Path(path)
    if not path.exists():
        return []
    contents = path.read_text()
    if complete and contents and not contents.endswith("\n"):
        raise RuntimeError(f"Truncated evidence in {path.name}")
    return [
        json.loads(line, object_pairs_hook=unique_fields if complete else None)
        for line in contents.splitlines(keepends=True)
        if line.endswith("\n") and line.strip()
    ]


def has_manifest(state):
    return (Path(state) / "manifest.json").exists()


def load_manifest(state):
    candidate = Path(state) / "manifest.json"
    if candidate.exists():
        return json.loads(candidate.read_text())
    return {"groups": []}


def duration(seconds):
    if seconds is None:
        return "—"
    return f"{seconds / 60:.2f} min"


def clean_error(message):
    # Remove terminal hyperlinks, CSI sequences and control characters except line feeds.
    message = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]", "", message)
    return re.sub(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]", "", message).strip()


def error_excerpt(messages):
    """Share 8 KiB across errors, keeping derivation names and trailing assertions."""
    limit = 8 * 1024
    marker = b"\n... [truncated] ...\n"
    parts = [message.encode() for message in messages]
    available = limit - 2 * (len(parts) - 1)
    if sum(map(len, parts)) <= available:
        return "\n\n".join(messages)
    share = available // len(parts)
    if share < len(marker) + 2:
        parts, share = [b"\n\n".join(parts)], limit
    half = (share - len(marker)) // 2
    return b"\n\n".join(
        part if len(part) <= share else part[:half] + marker + part[-half:]
        for part in parts
    ).decode(errors="ignore")


def _target_identity(attempt, item):
    return (attempt, item["drv"], tuple(sorted(item.get("outputs") or ())))


def evaluate_group_targets(manifest, events, pass_name, *, vm_only=False):
    scoped = [event for event in events if event.get("pass") == pass_name]
    attempts = {event["phase"]: event["attempt"] for event in scoped if event["kind"] == "build-start"}
    completed = {event["attempt"]: event for event in scoped if event["kind"] == "build"}
    targets = {
        _target_identity(event["attempt"], event): event
        for event in scoped
        if event["kind"] == "target" and "drv" in event
    }

    results = []
    for group in manifest.get("groups", []):
        group_name = group["name"]
        for item in group.get("entries", []):
            is_vm = bool(item.get("vm") or group.get("vm"))
            if vm_only and not is_vm:
                continue
            attempt = attempts.get(group_name)
            if attempt is None:
                results.append({
                    **item,
                    "phase": group_name,
                    "pass": pass_name,
                    "attempt": None,
                    "vm": is_vm,
                    "success": False,
                    "source": "skipped",
                    "buildSeconds": None,
                    "restoreSeconds": None,
                })
                continue
            batch = completed.get(attempt, {})
            target = targets.get(_target_identity(attempt, item), {})
            matches = (
                target.get("drv") == item["drv"]
                and set(target.get("outputs", [])) == set(item["outputs"])
            )
            raw_source = target.get("source", "failed") if matches else "failed"
            canonical_source = SOURCE_LABELS.get(raw_source, "failed")
            fresh_or_clean = (
                batch.get("returncode") == 0
                or canonical_source in ("executed", "cache restored")
            )
            success = bool(
                matches
                and target.get("success", False)
                and "returncode" in batch
                and fresh_or_clean
                and not batch.get("evidenceError")
            )
            if not success and canonical_source not in ("skipped", "failed"):
                canonical_source = "failed"
            results.append({
                **item,
                "phase": group_name,
                "pass": pass_name,
                "attempt": attempt,
                "vm": is_vm,
                "success": success,
                "source": canonical_source,
                "buildSeconds": target.get("buildSeconds") if matches else None,
                "restoreSeconds": target.get("restoreSeconds") if matches else None,
            })
    return results


def current_vm_results(manifest, events, pass_name):
    return evaluate_group_targets(manifest, events, pass_name, vm_only=True)


def upgrade_declarations(manifest, inventory):
    """Match scheduled targets to nix-eval-jobs and the private cache policy."""
    jobs = {}
    warnings = {}
    for item in inventory:
        name = item["attr"]
        if item.get("error") or name in jobs:
            raise RuntimeError(f"Failed or duplicate upgrade evaluation: {name}")
        jobs[name] = (item["drvPath"], sorted(item["outputs"].values()))
        allowed = item["extraValue"]["warnings"]
        if allowed is not None:
            if (
                not isinstance(allowed, list) or not allowed
                or not all(isinstance(value, str) and value.strip() for value in allowed)
                or len(set(allowed)) != len(allowed) or list(item["outputs"]) != ["out"]
            ):
                raise RuntimeError(f"Invalid upgrade check declaration: {name}")
            warnings[name] = allowed
    private = (manifest.get("cache") or {}).get("privateBuilds") or []
    roots = {drv for drv, _ in jobs.values()} | {item["drv"] for item in private}
    if set(manifest.get("roots") or []) != roots:
        raise RuntimeError("Upgrade roots do not match the declared builds")

    def private_targets(entries):
        return sorted((e["name"], e["drv"], sorted(e["outputs"])) for e in entries)

    for group in manifest["groups"]:
        if group["name"] == "private":
            entries = group["entries"]
            if (
                not private or group["vm"] is not None
                or any(e.get("vm") or e.get("prepares") or not e["outputs"] for e in entries)
                or private_targets(entries) != private_targets(private)
            ):
                raise RuntimeError("Scheduled private builds disagree with the cache policy")
            private = []
            continue
        for entry in group["entries"]:
            if jobs.pop(entry["name"], None) != (entry["drv"], sorted(entry["outputs"])):
                raise RuntimeError(f"Manifest disagrees with evaluation for {entry['name']}")
    if private:
        raise RuntimeError("Missing private build group in upgrade manifest")
    if jobs:
        raise RuntimeError("Unscheduled jobs in upgrade evaluation")
    return warnings


def validate_result(job, result, allowed):
    warnings = result.get("warnings") if isinstance(result, dict) else None
    if not (
        isinstance(warnings, list)
        and all(isinstance(item, str) and item in allowed for item in warnings)
        and warnings == sorted(set(warnings))
        and type(result.get("version")) is int
        and result == {
            "version": 1, "mode": "upgrade", "job": job, "required": "passed", "warnings": warnings,
        }
    ):
        raise ValueError(f"Invalid upgrade result for {job}")


def upgrade_warnings(state, manifest, events, targets, include_vms):
    """Match the latest successful attempts to the candidate, VM plan and declared checks."""
    upgrade = manifest["upgrade"]
    candidate = json.loads((state / "update/update.json").read_text())
    if (
        candidate["head"] != upgrade["head"] or candidate["lane"] != upgrade["lane"]
        or candidate["scope"] != manifest["scope"]
    ):
        raise RuntimeError("Upgrade manifest does not match the prepared candidate")
    inventory = read_records(state / "evaluation.jsonl", complete=True)
    if not inventory or upgrade_declarations(manifest, inventory) != upgrade["warnings"]:
        raise RuntimeError("Upgrade declarations do not match the candidate evaluation")

    vm_groups = [group["name"] for group in manifest["groups"] if group["vm"]]
    cached = []
    uncached = []
    if include_vms and vm_groups:
        plans = [event for event in events if event["kind"] == "vm-plan"]
        if len(plans) != 1 or plans[0]["candidate"] != upgrade["head"] or plans[0]["pass"] != "candidate":
            raise RuntimeError("Missing or conflicting candidate VM plan")
        cached = plans[0]["cachedGroups"]
        uncached = plans[0]["uncachedGroups"]
        if sorted(cached + uncached) != sorted(vm_groups):
            raise RuntimeError("VM plan does not match the upgrade manifest")
        instantiated = {
            e["phase"].removeprefix("instantiate-"): e["returncode"] for e in events
            if e["kind"] == "phase" and e["phase"].startswith("instantiate-")
        }
        if set(instantiated) != set(uncached) or any(type(rc) is not int or rc for rc in instantiated.values()):
            raise RuntimeError("Missing or failed VM instantiation for the upgrade plan")

    attempts = defaultdict(list)
    for event in events:
        if event["kind"] in ATTEMPT_EVENTS:
            attempts[event["attempt"]].append(event)
    expected = defaultdict(list)
    for target in targets:
        expected[target["attempt"]].append(target)
    phases = {item["phase"] for item in targets}
    if any(
        not attempt or rows[0]["kind"] != "build-start" or rows[0]["phase"] not in phases
        for attempt, rows in attempts.items()
    ):
        raise RuntimeError("Unexpected upgrade group or orphaned attempt in candidate evidence")

    warnings = {}
    pending_uploads = set()
    tiers = {"public", "private"} if (manifest.get("cache") or {}).get("private") else {"public"}
    pending = dict(upgrade["prechecks"])
    evaluations = [e for e in events if e["kind"] == "phase" and e["phase"] == "evaluate"]
    if len(evaluations) != 1 or evaluations[0]["returncode"] != 0 or evaluations[0].get("prechecks") != pending:
        raise RuntimeError("Upgrade prechecks do not match the original evaluation")
    for event in events:
        if event["kind"] == "precheck":
            result = event["upgradeResult"]
            job = result["job"]
            if event["candidate"] != upgrade["head"] or job not in pending:
                raise RuntimeError(f"Unexpected upgrade precheck: {job}")
            validate_result(job, result, pending.pop(job).values())
            if result["warnings"]:
                warnings[job] = result["warnings"]
        if event["kind"] == "cache-error" or (
            event["kind"] in {"cache-upload", "cache-checkpoint"} and event["returncode"] != 0
        ):
            raise RuntimeError("Cache publication failed")
        if event["kind"] == "cache-upload" and event.get("dryRun"):
            tier = event.get("tier", "public")
            if tier not in tiers or event.get("candidate") != upgrade["head"]:
                raise RuntimeError("Cache batch does not match the candidate")
            pending_uploads.add((event["phase"], tier))
        if event["kind"] == "cache-checkpoint" and "dryRunCandidate" in event:
            tier = event.get("tier", "public")
            if tier not in tiers or event["dryRunCandidate"] != upgrade["head"] or event["phase"] not in {
                "publish-dependencies", *(f"publish-{group}" for group in uncached),
            }:
                raise RuntimeError("Registry probe does not match the candidate")
            pending_uploads.discard((event["phase"], tier))
            label = event["phase"] if len(tiers) == 1 else f"{event['phase']} ({tier})"
            warnings[label] = ["Registry unreachable. Signed cache publication skipped"]
    if pending:
        raise RuntimeError(f"Missing upgrade prechecks: {', '.join(sorted(pending))}")
    if include_vms and pending_uploads:
        missing = ", ".join(f"{phase} ({tier})" for phase, tier in sorted(pending_uploads))
        raise RuntimeError(f"Missing cache publication checkpoint: {missing}")
    for attempt, items in expected.items():
        phase = items[0]["phase"]
        stage = "vm" if phase in vm_groups and phase not in cached else "build"
        records = attempts[attempt]
        if (
            [e["kind"] for e in records] != ["build-start"] + ["target"] * len(items) + ["build"]
            or any(
                e.get("candidate") != upgrade["head"] or e.get("stage") != stage
                or e["phase"] != phase or e.get("pass") != "candidate"
                for e in records
            )
            or type(records[-1]["returncode"]) is not int or records[-1]["returncode"] != 0
        ):
            raise RuntimeError(f"Incomplete or conflicting upgrade evidence for group {phase}")
        remaining = {(item["name"], item["drv"], tuple(item["outputs"])) for item in items}
        for event in records[1:-1]:
            name = event["name"]
            key = (name, event["drv"], tuple(event["outputs"]))
            if (
                key not in remaining or event.get("success") is not True
                or event.get("vm") is not (phase in vm_groups)
                or event["source"] not in {"executed", "local reuse", "concurrent reuse", "cache restored"}
                or (phase in cached and event["source"] not in {"local reuse", "cache restored"})
            ):
                raise RuntimeError(f"Invalid upgrade target evidence for group {phase}")
            remaining.remove(key)
            if name in upgrade["warnings"]:
                result = event.get("upgradeResult")
                validate_result(name, result, upgrade["warnings"][name])
                if result["warnings"]:
                    warnings[name] = result["warnings"]
            elif "upgradeResult" in event:
                raise RuntimeError(f"Unexpected upgrade result for {name}")
    return warnings


def verify_results(state, pass_name="candidate", *, include_vms=True, skip_groups=()):
    state = Path(state)
    if not has_manifest(state):
        raise RuntimeError(f"CI manifest not found in {state}")
    manifest = load_manifest(state)
    events = read_records(state / "timings.jsonl", complete="upgrade" in manifest)
    if "upgrade" not in manifest and any("upgradeResult" in e or e.get("kind") == "vm-plan" for e in events):
        raise RuntimeError("Upgrade results require an upgrade manifest")
    all_targets = evaluate_group_targets(manifest, events, pass_name)
    if not all_targets:
        raise RuntimeError(f"Manifest in {state} defines no required CI targets")
    skip_set = set(skip_groups or ())
    if "upgrade" in manifest and (pass_name != "candidate" or skip_set):
        raise RuntimeError("Upgrade verification requires all candidate groups")
    required_targets = [
        item
        for item in all_targets
        if item["phase"] not in skip_set and (include_vms or not item["vm"])
    ]
    if not required_targets:
        print(f"{pass_name}: no non-VM targets required (VM groups skipped)", flush=True)
        return
    completed = {
        event["attempt"]: event
        for event in events
        if event.get("pass") == pass_name and event["kind"] == "build"
    }
    name_counts = {}
    for item in required_targets:
        name_counts[item["name"]] = name_counts.get(item["name"], 0) + 1

    def label_for(item):
        if name_counts.get(item["name"], 0) > 1 and item.get("drv"):
            return f"{item['name']} ({Path(item['drv']).name[:12]})"
        return item["name"]

    incomplete = sorted({
        label_for(item)
        for item in required_targets
        if not item["success"] or completed.get(item["attempt"], {}).get("returncode") != 0
    })
    details = {}
    if "upgrade" in manifest and not incomplete:
        details["warnings"] = upgrade_warnings(state, manifest, events, required_targets, include_vms)
        details["candidate"] = manifest["upgrade"]["head"]
        details["complete"] = include_vms
    record(
        state,
        {
            "kind": "verification",
            "pass": pass_name,
            "expected": len(required_targets),
            "incomplete": incomplete,
            **details,
        },
    )
    if incomplete:
        raise RuntimeError("Required CI targets incomplete: " + ", ".join(incomplete))
    print(f"{pass_name}: all {len(required_targets)} required targets succeeded", flush=True)


def check_vm_source(rows, name, filename, head):
    """Only the VM runner for this group can supply its instantiation and attempts."""
    group = None
    built = False
    for event in rows:
        kind = event["kind"]
        if kind in {"vm-plan", "precheck", "evaluation", "verification"} or (kind == "phase" and event["phase"] == "evaluate"):
            raise RuntimeError(f"Stage 1 evidence in VM timings: {name}")
        if kind == "phase" and event["phase"].startswith("instantiate-"):
            phase = event["phase"].removeprefix("instantiate-")
            if group not in (None, phase) or event["returncode"] != 0:
                raise RuntimeError(f"Invalid VM instantiation in {name}")
            group = phase
        if (
            (event.get("dryRun") or "dryRunCandidate" in event)
            and (not group or event["phase"] != f"publish-{group}")
        ):
            raise RuntimeError(f"Invalid cache publication phase in {name}")
        if kind in ATTEMPT_EVENTS:
            if (
                not group or event["phase"] != group or event.get("stage") != "vm"
                or event.get("candidate") != head or event.get("pass") != "candidate"
            ):
                raise RuntimeError(f"Invalid VM timing source: {name}")
            built |= kind == "build"
    if not built or name not in {filename, f"timings-{group}.jsonl"}:
        raise RuntimeError(f"Missing or mismatched VM instantiation in {name}")


def merge_timings(state, sources, *, filename="timings.jsonl"):
    """Merge per-runner timings.jsonl streams into <state>/timings.jsonl with exact line deduplication."""
    state = Path(state).resolve()
    state.mkdir(parents=True, exist_ok=True)
    destination = state / filename
    seen = set()
    upgrade = load_manifest(state).get("upgrade")
    for existing in read_records(destination, complete=bool(upgrade)):
        seen.add(json.dumps(existing, sort_keys=True, separators=(",", ":")))

    new_events = []
    for raw_source in sources:
        source_path = Path(raw_source)
        if source_path.is_dir():
            source_path = source_path / filename
        if not source_path.exists():
            raise RuntimeError(f"Timings source not found: {source_path}")
        if source_path.resolve() == destination.resolve():
            continue
        if upgrade:
            rows = read_records(source_path, complete=True)
            check_vm_source(rows, source_path.name, filename, upgrade["head"])
        else:
            rows = [json.loads(line) for line in source_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        for parsed in rows:
            canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":"))
            if canonical not in seen:
                seen.add(canonical)
                new_events.append(parsed)

    if new_events:
        with destination.open("a", encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            for item in new_events:
                stream.write(json.dumps(item) + "\n")
            stream.flush()
    print(f"Merged {len(new_events)} timing events into {destination}", flush=True)
    return len(new_events)


def latest_verification(events):
    return next((e for e in reversed(events) if e["kind"] in {"verification", "build-start"}), {})


def warning_section(warnings):
    if not warnings:
        return ""
    items = [f"- `{job}` — {message}" for job, messages in sorted(warnings.items()) for message in messages]
    return "\n### Upgrade warnings\n\n" + "\n".join(items) + "\n"


def render(state):
    state = Path(state)
    events = read_records(state / "timings.jsonl")
    lines = ["## Nix build and VM results"]
    attempts = defaultdict(dict)
    for event in events:
        if event["kind"] in {"build-start", "build-error", "build"}:
            attempts[event["pass"], event["phase"], event["attempt"]][event["kind"]] = event
    # First appearance orders attempts even when an earlier build finishes after a retry.
    latest = {(revision, phase): rows for (revision, phase, _), rows in attempts.items()}
    for (revision, phase), rows in latest.items():
        batch = rows.get("build", {})
        first = rows.get("build-error", {})
        if batch.get("returncode") == 0 or not (batch or first):
            continue
        event = batch or first
        log = event.get("log") or first.get("log") or rows.get("build-start", {}).get("log", "")
        message = batch.get("diagnostic") or first.get("message") or f"Nix exited with status {batch.get('returncode')}"
        # The job summary also goes through tee to the Actions command parser.
        text = html.escape(error_excerpt([clean_error(message)]), quote=False)
        text = text.replace("::", "&#58;&#58;").replace("##[", "&#35;&#35;[")
        lines += [
            "",
            f"### Nix build failure in {revision}/{phase}",
            "",
            f"Attempt `{event['attempt']}` · Log `{log}`",
        ]
        if first.get("time"):
            lines.append(f"First Nix error at {first['time']}.")
        lines += ["", f"<pre>{text}</pre>"]

    verification = latest_verification(events)
    manifest = load_manifest(state)
    if verification.get("complete") and "upgrade" in manifest:
        warnings = verification["warnings"]
        count = sum(map(len, warnings.values()))
        upgrade = manifest["upgrade"]
        lines += [
            "", f"Candidate `{upgrade['head']}` · `{upgrade['lane']}`",
            f"All {verification['expected']} required targets and {len(upgrade['prechecks'])} prechecks passed. Upgrade warnings: **{count}**.",
        ]
        if warnings:
            lines.append(warning_section(warnings))
    phases = [event for event in events if event["kind"] == "phase"]
    if phases:
        lines += [
            "",
            "### Preparation and publication",
            "",
            "| Phase | Exit status | Wall time |",
            "| --- | --- | --- |",
        ]
        for event in phases:
            lines.append(f"| {event['phase']} | {event['returncode']} | {duration(event['seconds'])} |")

    evaluations = [event for event in events if event["kind"] == "evaluation"]
    if evaluations:
        lines += [
            "",
            "### Inventory evaluation",
            "",
            "| Job | Result | Evaluation time |",
            "| --- | --- | --- |",
        ]
        for event in evaluations:
            lines.append(
                f"| {event['name']} | {'success' if event['success'] else 'failed'} | {duration(event['seconds'])} |"
            )

    cache_events = [
        event
        for event in events
        if event["kind"] in ("publication", "cache-upload", "cache-checkpoint", "cache-error")
    ]
    if cache_events:
        lines += [
            "",
            "### Cache publication",
            "",
            "NAR sizes are uncompressed. Upstream hits cover read-only substituters; target hits already exist in the destination cache.",
            "",
            "| Phase | Candidates | Excluded | Upstream hits | Target hits | Uploaded | NAR GiB | Uploads | Checkpoint wait | Result |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        by_phase = defaultdict(list)
        for event in cache_events:
            by_phase[event.get("phase", "publication"), event.get("tier", "public")].append(event)
        for (phase, tier), selected in by_phase.items():
            if (manifest.get("cache") or {}).get("private") or tier == "private":
                phase = f"{phase} ({tier})"
            publications = [e for e in selected if e["kind"] == "publication"]
            uploads = [e for e in selected if e["kind"] == "cache-upload"]
            checkpoints = [e for e in selected if e["kind"] == "cache-checkpoint"]
            candidates_total = sum(e.get("candidates", 0) for e in publications)
            excluded_total = sum(e.get("excluded", 0) for e in publications)
            upstream_total = sum(e.get("upstreamHits", 0) for e in publications)
            target_total = sum(e.get("targetHits", 0) for e in publications)
            successful = [e for e in uploads if e["returncode"] == 0 and not e.get("dryRun")]
            failed_any = (
                any(e["returncode"] for e in checkpoints)
                or any(e["kind"] == "cache-error" for e in selected)
            )
            status = "failed" if failed_any else ("complete" if checkpoints or uploads else "verified")
            if not failed_any and (any(e.get("dryRun") for e in uploads) or any("dryRunCandidate" in e for e in checkpoints)):
                status = "dry run"
            wait = sum(e["seconds"] for e in checkpoints) if checkpoints else None
            lines.append(
                f"| {phase} | {candidates_total} | {excluded_total} | {upstream_total} | "
                f"{target_total} | {sum(e['paths'] for e in successful)} | "
                f"{sum(e['narBytes'] for e in successful) / 1024 ** 3:.3f} | "
                f"{duration(sum(e['seconds'] for e in uploads))} | {duration(wait)} | {status} |"
            )
        for event in cache_events:
            if event["kind"] == "cache-error":
                lines += ["", f"Publisher failure in {event['phase']}: {event['error']}."]

    builds = [event for event in events if event["kind"] == "build"]
    if builds:
        lines += [
            "",
            "### Nix build groups",
            "",
            "| Revision | Group | Result | Wall time | After first error | Log |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for event in builds:
            status = "success" if event["returncode"] == 0 else event.get("signal", f"exit {event['returncode']}")
            lines.append(
                f"| {event['pass']} | {event['phase']} | {status} | {duration(event['seconds'])} | "
                f"{duration(event.get('afterErrorSeconds'))} | `{event.get('log', '')}` |"
            )

    for rows in attempts.values():
        if "build-start" in rows and "build" not in rows:
            event = rows["build-start"]
            lines += [
                "",
                f"Unfinished attempt: {event['pass']}/{event['phase']} "
                f"started at {event['started']} (`{event['attempt']}`); log: `{event.get('log', '')}`.",
            ]

    activities = [event for event in events if event["kind"] == "activity"]
    for source, title in (("build", "Longest builds"), ("restore", "Longest cache restores")):
        selected = [event for event in activities if event["source"] == source]
        if selected:
            lines += [
                "",
                "### " + title,
                "",
                "| Group | Store path | Activity | Elapsed |",
                "| --- | --- | --- | --- |",
            ]
            for event in sorted(selected, key=lambda item: item["seconds"], reverse=True)[:20]:
                status = "ended" if event["finished"] else "unfinished"
                lines.append(
                    f"| {event['phase']} | `{event['path']}` | {status} | {duration(event['seconds'])} |"
                )

    passes = list(dict.fromkeys(event["pass"] for event in events if event["kind"] == "build-start"))
    if not passes and any(g.get("vm") for g in manifest.get("groups", [])):
        passes = ["candidate"]
    tests = [result for pass_name in passes for result in current_vm_results(manifest, events, pass_name)]
    if tests:
        lines += [
            "",
            "### VM results",
            "",
            "| Revision | Test | Source | Result | Execution | Restore |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for event in tests:
            result_label = (
                "success"
                if event["success"]
                else ("skipped" if event["source"] == "skipped" else "failed")
            )
            lines.append(
                f"| {event['pass']} | {event['name']} | {event['source']} | {result_label} | "
                f"{duration(event['buildSeconds'])} | {duration(event['restoreSeconds'])} |"
            )
        expected = {
            item["name"]
            for group in manifest.get("groups", [])
            for item in group.get("entries", [])
            if item.get("vm") or group.get("vm")
        }
        vm_group_names = {
            group["name"]
            for group in manifest.get("groups", [])
            if group.get("vm") or any(item.get("vm") for item in group.get("entries", []))
        }
        for pass_name in dict.fromkeys(event["pass"] for event in tests):
            fresh = {
                event["name"]
                for event in tests
                if event["pass"] == pass_name and event["source"] == "executed" and event["success"]
            }
            seconds = sum(
                event["seconds"]
                for event in builds
                if event["pass"] == pass_name and event["phase"] in vm_group_names
            )
            completeness = (
                "all required VM tests freshly executed"
                if fresh == expected
                else "includes reuse, skipped, or failed tests"
            )
            lines += [
                "",
                f"**{pass_name}:** VM stage wall time {duration(seconds)}; "
                f"{len(fresh)}/{len(expected)} freshly executed ({completeness}).",
            ]

    evidence = [event for event in events if event["kind"] == "vm-evidence"]
    if evidence:
        lines += [
            "",
            "### VM evidence",
            "",
            "| Revision | Group | Test | Files | Evidence |",
            "| --- | --- | --- | --- | --- |",
        ]
        for event in evidence:
            lines.append(
                f"| {event['pass']} | {event['phase']} | {event['name']} | {event.get('files', '—')} | `{event['path']}` |"
            )
    for event in events:
        if event["kind"] == "evidence-missing":
            lines += ["", f"VM output unavailable for {event['pass']}/{event['name']}: `{event['output']}`."]
        if event["kind"] == "evidence-error":
            lines += ["", f"Evidence collection failed for {event['phase']}: {event['error']}."]

    samples = read_records(state / "resources.jsonl")
    lines += ["", "### Runner resources", ""]
    if samples:
        gib = 1024 ** 3
        used = max(sample["memoryTotal"] - sample["memoryAvailable"] for sample in samples)
        lines += [
            f"- Host memory used peak (sampled): {used / gib:.2f} GiB.",
            f"- Host swap used peak (sampled): {max(s['swapUsed'] for s in samples) / gib:.2f} GiB.",
            f"- Minimum disk available (sampled): {min(s['diskFree'] for s in samples) / gib:.2f} GiB.",
        ]
        peaks = [s["containerMemoryPeak"] for s in samples if "containerMemoryPeak" in s]
        if peaks:
            lines.append(f"- Container memory peak (cgroup): {max(peaks) / gib:.2f} GiB.")
        cpus = [s["cpuPercent"] for s in samples if "cpuPercent" in s]
        if cpus:
            lines.append(f"- CPU utilization: mean {sum(cpus) / len(cpus):.1f}%, peak {max(cpus):.1f}% (sampled).")
        counters = [s["memoryEvents"] for s in samples if "memoryEvents" in s]
        if counters:
            killed = counters[-1].get("oom_kill", 0) - counters[0].get("oom_kill", 0)
            lines.append(f"- Container OOM kills during monitoring: {killed}.")
            for key, label in (("max", "Memory limit hits"), ("sock_throttled", "Socket memory throttling events")):
                if any(key in counter for counter in counters):
                    lines.append(f"- {label}: {counters[-1].get(key, 0) - counters[0].get(key, 0)}.")
    else:
        lines.append("Resource samples are unavailable.")

    for filename in ("oom-kernel.log", "oom-userspace.log", "monitor.log"):
        path = state / filename
        if path.exists() and path.read_text().strip() not in ("", "-- No entries --"):
            lines += ["", f"{filename}:", "```text", *path.read_text().splitlines()[-40:], "```"]
    return "\n".join(lines) + "\n"


def run_phase(state, phase, command):
    started, start = utc_now(), time.monotonic()
    caller_path = os.environ.get("NIX_CI_CALLER_PATH")
    child_env = None
    if caller_path is not None:
        child_env = dict(os.environ)
        child_env.pop("NIX_CI_CALLER_PATH", None)
        if caller_path:
            child_env["PATH"] = caller_path
    result = subprocess.run(command, env=child_env)
    record(
        state,
        {
            "kind": "phase",
            "phase": phase,
            "started": started,
            "seconds": time.monotonic() - start,
            "returncode": result.returncode,
        },
    )
    return result.returncode if result.returncode >= 0 else 128 - result.returncode
