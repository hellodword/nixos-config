#!/usr/bin/env python3
"""Build evaluated derivations by execution group, classify sources, and collect VM evidence."""

from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

try:
    from .report import (
        clean_error, error_excerpt, has_manifest, load_manifest, read_records, record,
        unique_fields, utc_now, validate_result, verify_results,
    )
except ImportError:
    from report import (
        clean_error, error_excerpt, has_manifest, load_manifest, read_records, record,
        unique_fields, utc_now, validate_result, verify_results,
    )


# Nix internal-json activity types (src/libutil/include/nix/util/logging.hh).
BUILD_GROUP, BUILD, SUBSTITUTE = 104, 105, 108
PROGRESS = 105
FOLLOW_ON_ERROR = re.compile(r"^(?:error: )?build of |^ *Reason: \d+ dependenc(?:y|ies) failed\b", re.MULTILINE)


def build_diagnostic(messages):
    # Nix repeats builder errors before reporting failed dependents and the final build set.
    distinct = dict.fromkeys(messages)
    causes = [message for message in distinct if not FOLLOW_ON_ERROR.search(message)]
    return error_excerpt(causes or distinct)


def valid_paths(paths, *, timeout=None):
    if not paths:
        return set()
    result = subprocess.run(
        ["nix-store", "--check-validity", "--print-invalid", *paths],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        timeout=timeout,
    )
    return set(paths) - set(result.stdout.splitlines())


def probe_available_outputs(target_outputs):
    """Return (available_paths_set, elapsed_seconds) across local store and configured substituters."""
    unique_outputs = sorted(set(target_outputs))
    if not unique_outputs:
        return set(), 0.0
    check_start = time.monotonic()
    already_valid = valid_paths(unique_outputs)
    pending_outputs = sorted(set(unique_outputs) - already_valid)
    fetchable = set()
    if pending_outputs:
        probe = subprocess.run(
            ["nix", "build", "--dry-run", "--keep-going", *pending_outputs],
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0:
            in_fetch_block = False
            for raw_line in probe.stderr.splitlines():
                stripped = raw_line.strip()
                if not stripped:
                    continue
                if not raw_line[:1].isspace():
                    in_fetch_block = "will be fetched" in stripped
                elif in_fetch_block and stripped.startswith("/nix/store/"):
                    fetchable.add(stripped)
    return already_valid | fetchable, time.monotonic() - check_start


def execution(entry):
    """Strict checks expose the substitutable test behind their local policy gate."""
    return entry.get("rawCheck", entry)


def resolve_prepared_entries(entries):
    """Partition entries into active build entries and bypassed entries whose prepared targets are cached."""
    prepared_candidates = [entry for entry in entries if entry.get("prepares")]
    if not prepared_candidates:
        return list(entries), {}, 0.0

    target_outputs = [
        path for entry in prepared_candidates for path in execution(entry["prepares"])["outputs"]
    ]
    available, elapsed = probe_available_outputs(target_outputs)
    cached_drvs = {
        entry["prepares"]["drv"]
        for entry in prepared_candidates
        if set(execution(entry["prepares"])["outputs"]) <= available
    }

    active = []
    bypassed = {}
    for entry in entries:
        prep = entry.get("prepares")
        if prep and prep["drv"] in cached_drvs:
            bypassed[(entry["drv"], tuple(sorted(entry.get("outputs") or ())))] = elapsed
        else:
            active.append(entry)
    return active, bypassed, elapsed


def previous_targets(state, context):
    """Carry measured work across attempts of the same group and candidate."""
    return {
        (event["drv"], tuple(sorted(event["outputs"]))): event
        for event in read_records(state / "timings.jsonl")
        if event["kind"] == "target"
        and all(event.get(key) == context.get(key) for key in ("pass", "phase", "candidate"))
    }


def record_target(state, target, upgrade, previous):
    """Check reused VM outputs and mixed-check results before reporting success."""
    prior = previous.get((target["drv"], tuple(sorted(target["outputs"]))), {})
    for key in ("buildSeconds", "restoreSeconds"):
        if prior.get(key) is not None:
            target[key] = prior[key] + (target[key] or 0)
    if upgrade and target["success"]:
        name = target["name"]
        allowed = upgrade["warnings"].get(name)
        try:
            if (target["vm"] or allowed) and target["source"] in ("local reuse", "concurrent reuse"):
                subprocess.run(["nix-store", "--verify-path", *target["outputs"]], check=True)
            if allowed is not None:
                output, = target["outputs"]
                path = Path(output) / "upgrade-result.json"
                if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
                    raise ValueError("Expected a regular upgrade result file")
                result = json.loads(path.read_bytes(), object_pairs_hook=unique_fields)
                validate_result(name, result, allowed)
                target["upgradeResult"] = result
        except (ValueError, OSError, subprocess.CalledProcessError) as error:
            message = f"Missing or invalid upgrade evidence for {name}"
            record(state, {**target, "kind": "evidence-error", "success": False, "error": message})
            raise RuntimeError(message) from error
    record(state, target)


def plan_vms(*, state, pass_name="candidate", output_json=None):
    """Classify VM groups into cached (verified signature + NAR) vs uncached for dynamic matrices."""
    state = Path(state).resolve()
    manifest = load_manifest(state)
    upgrade = manifest.get("upgrade")
    all_groups = manifest.get("groups", [])
    vm_groups = [group for group in all_groups if group.get("vm") is not None]
    all_vm_outputs = [
        out
        for group in vm_groups
        for entry in group.get("entries", [])
        for out in (execution(entry).get("outputs") or [])
    ]
    available, dry_elapsed = probe_available_outputs(all_vm_outputs)
    already_valid = valid_paths(all_vm_outputs)

    uncached_groups = []
    cached_groups = []
    uncached_vm_drvs = set()
    uncached_vm_names = set()

    for group in vm_groups:
        group_name = group["name"]
        entries = group.get("entries", [])
        group_outputs = [
            out
            for entry in entries
            for out in (execution(entry).get("outputs") or [])
        ]
        can_substitute = (
            bool(entries)
            and all(bool(execution(entry).get("outputs")) for entry in entries)
            and set(group_outputs) <= available
        )
        restore_seconds = dry_elapsed
        is_cached = False
        if can_substitute:
            pending_group_outputs = sorted(set(group_outputs) - already_valid)
            if pending_group_outputs:
                sub_start = time.monotonic()
                sub_res = subprocess.run(
                    ["nix", "build", "--no-link", "--max-jobs", "0", *pending_group_outputs],
                    capture_output=True,
                    text=True,
                )
                restore_seconds = time.monotonic() - sub_start
                if sub_res.returncode == 0 and set(group_outputs) <= valid_paths(group_outputs):
                    already_valid.update(group_outputs)
                    is_cached = True
            elif set(group_outputs) <= valid_paths(group_outputs):
                is_cached = True

        if is_cached:
            cached_groups.append(group_name)
            started = utc_now()
            context = {"pass": pass_name, "phase": group_name, "attempt": uuid.uuid4().hex}
            if upgrade:
                context.update(candidate=upgrade["head"], stage="build")
            previous = previous_targets(state, context)
            record(state, {**context, "kind": "build-start", "started": started, "log": ""})
            try:
                collect_vm_evidence(
                    [{**entry, "vm": True} for entry in entries],
                    state,
                    context,
                )
            except Exception as error:
                record(state, {**context, "kind": "evidence-error", "error": str(error)})
                if upgrade:
                    raise
            gates = [entry["drv"] + "^*" for entry in entries if entry.get("rawCheck")]
            if gates:
                # Only local policy checks can run here, after every VM output is realized.
                subprocess.run(
                    ["nix", "build", "--no-link", "--print-build-logs", "--builders", "",
                     "--option", "system-features", "", *gates],
                    check=True,
                )
            for entry in entries:
                local = set(execution(entry)["outputs"]).isdisjoint(pending_group_outputs)
                record_target(
                    state,
                    {
                        **context,
                        "kind": "target",
                        **entry,
                        "vm": True,
                        "source": "local reuse" if local else "cache restored",
                        "success": True,
                        "buildSeconds": None,
                        "restoreSeconds": restore_seconds,
                    },
                    upgrade,
                    previous,
                )
            record(
                state,
                {
                    **context,
                    "kind": "build",
                    "started": started,
                    "seconds": restore_seconds,
                    "returncode": 0,
                    "command": ["nix-ci", "plan-vms"],
                    "log": "",
                },
            )
            link_job_outputs(state, manifest)
        else:
            uncached_groups.append(group_name)
            for entry in entries:
                if entry.get("drv"):
                    uncached_vm_drvs.add(entry["drv"])
                if entry.get("name"):
                    uncached_vm_names.add(entry["name"])

    # If a non-VM group already ran (e.g. `run-groups --mode non-vm`) and bypassed a `prepares` driver
    # because `--dry-run` saw an untrusted/corrupted narinfo that `--max-jobs 0` just rejected,
    # realize those uncached drivers now so Stage 1 publishes their redistributable inputs.
    if uncached_groups:
        existing_events = read_records(state / "timings.jsonl")
        executed_non_vm_phases = {
            event.get("phase")
            for event in existing_events
            if event.get("pass") == pass_name and event.get("kind") == "build"
        }
        for non_vm_group in all_groups:
            if non_vm_group.get("vm") is not None or non_vm_group["name"] not in executed_non_vm_phases:
                continue
            group_entries = non_vm_group.get("entries", [])
            needs_driver_build = False
            adjusted_entries = []
            for entry in group_entries:
                prep = entry.get("prepares")
                if prep and (
                    prep.get("drv") in uncached_vm_drvs or prep.get("name") in uncached_vm_names
                ):
                    outputs = entry.get("outputs") or []
                    if not outputs or not (set(outputs) <= valid_paths(outputs)):
                        needs_driver_build = True
                        stripped = {k: v for k, v in entry.items() if k != "prepares"}
                        adjusted_entries.append(stripped)
                        continue
                adjusted_entries.append(entry)
            if needs_driver_build:
                run_build(
                    adjusted_entries,
                    state=state,
                    phase=non_vm_group["name"],
                    pass_name=pass_name,
                    jobs=non_vm_group.get("maxJobs"),
                    kvm=bool(non_vm_group.get("kvm", False)),
                    upgrade=upgrade,
                )
                link_job_outputs(state, manifest)

    payload = {
        "uncachedGroups": uncached_groups,
        "cachedGroups": cached_groups,
    }
    if upgrade:
        record(state, {"kind": "vm-plan", "pass": pass_name, "candidate": upgrade["head"], **payload})
    if output_json is not None:
        out_path = Path(output_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    if gh_output := os.environ.get("GITHUB_OUTPUT"):
        with Path(gh_output).open("a", encoding="utf-8") as stream:
            stream.write(f"vm-groups={json.dumps(uncached_groups)}\n")
            stream.write(f"has-vms={'true' if uncached_groups else 'false'}\n")
    print(json.dumps(payload), flush=True)
    return payload


def collect_vm_evidence(entries, state, context):
    """Copy guest screenshots, OCR JSON, and diagnostics from realized/retained VM outputs."""
    state = Path(state)
    for entry in entries:
        if not entry.get("vm"):
            continue
        destination = state / "vm" / context["pass"] / entry["name"] / context["attempt"]
        for output in execution(entry)["outputs"]:
            source = Path(output)
            if source.is_dir():
                shutil.copytree(source, destination / source.name, symlinks=True, dirs_exist_ok=True)
            elif source.exists():
                destination.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination / source.name, follow_symlinks=False)
            else:
                record(
                    state,
                    {
                        **context,
                        "kind": "evidence-missing",
                        "name": entry["name"],
                        "output": output,
                    },
                )
                print(f"{entry['name']} evidence output unavailable: {output}", flush=True)
        if destination.exists():
            for parent in destination.parents:
                if parent == state:
                    break
                parent.chmod(0o755)
            for path in (destination, *destination.rglob("*")):
                if not path.is_symlink():
                    path.chmod(0o755 if path.is_dir() else 0o644)
        files = sum(path.is_file() for path in destination.rglob("*")) if destination.exists() else 0
        if files:
            record(
                state,
                {
                    **context,
                    "kind": "vm-evidence",
                    "name": entry["name"],
                    "path": str(destination.relative_to(state)),
                    "files": files,
                },
            )
            print(f"{entry['name']} evidence: {destination} ({files} files)", flush=True)


def run_build(
    entries,
    *,
    state,
    phase,
    pass_name="candidate",
    jobs=None,
    kvm=False,
    github_actions=False,
    upgrade=None,
):
    """Execute one build group, stream Nix internal-json events, and classify target outcomes."""
    state = Path(state)
    if not entries:
        return
    state.mkdir(parents=True, exist_ok=True)
    context = {"pass": pass_name, "phase": phase, "attempt": uuid.uuid4().hex}
    if upgrade:
        context.update(candidate=upgrade["head"], stage="vm" if any(e.get("vm") for e in entries) else "build")
    previous = previous_targets(state, context)
    log_path = Path("logs") / pass_name / phase / (context["attempt"] + ".log")
    console_log = state / log_path
    console_log.parent.mkdir(parents=True, exist_ok=True)
    started, start = utc_now(), time.monotonic()
    record(state, {**context, "kind": "build-start", "started": started, "log": str(log_path)})

    active_entries, bypassed_entries, _ = resolve_prepared_entries(entries)
    paths = [path for entry in active_entries for path in execution(entry)["outputs"]]
    present_before = valid_paths(paths)
    active, activities, build_groups = {}, [], set()
    command = ["nix", "build", "--no-link", "--print-build-logs", "--keep-going"]
    hook = state / "cache" / "post-build-hook"
    if hook.exists():
        command += ["--option", "post-build-hook", str(hook.resolve())]
    if kvm:
        command += ["--option", "system-features", "nixos-test benchmark big-parallel kvm"]
    has_vm = any(entry.get("vm") for entry in active_entries)
    if has_vm:
        command += ["--keep-failed"]
    if jobs is not None:
        command += ["--max-jobs", str(jobs)]
    command += [entry["drv"] + "^*" for entry in active_entries]

    collection_error = None
    first_error = None
    diagnostics = []

    def report_error(message, now):
        nonlocal first_error
        if first_error is not None:
            return
        first_error = {
            **context,
            "kind": "build-error",
            "time": utc_now(),
            "seconds": now - start,
            "message": message,
            "log": str(log_path),
        }
        record(state, first_error)
        if github_actions:
            escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
            print("::error::" + escaped, file=sys.stderr, flush=True)

    def consume(line):
        event = json.loads(line)
        now = time.monotonic()
        if event["action"] == "start" and event.get("type") == BUILD_GROUP:
            build_groups.add(event["id"])
        elif (
            event["action"] == "result"
            and event.get("type") == PROGRESS
            and event["id"] in build_groups
            and event["fields"][3] > 0
        ):
            report_error(
                f"Nix reported a failed build in {pass_name}/{phase}; independent builds continue. Log: {log_path}",
                now,
            )
        elif event["action"] == "start" and event.get("type") in (BUILD, SUBSTITUTE):
            activity = {"type": event["type"], "path": event["fields"][0], "start": now}
            active[event["id"]] = activity
            activities.append(activity)
        elif event["action"] == "stop" and event["id"] in active:
            active.pop(event["id"])["stop"] = now
        elif event["action"] == "msg" and event.get("level") == 0:
            message = clean_error(event.get("raw_msg") or event.get("msg", ""))
            if message:
                message = error_excerpt([message])
                diagnostics.append(message)
                if "raw_msg" in event or message.startswith("error:"):
                    report_error(message, now)

    if not active_entries:
        console_log.write_text("All prepared targets in group are already cached.\n")
        returncode = 0
    else:
        with tempfile.NamedTemporaryFile(dir=state, prefix="nix-events-", suffix=".jsonl") as log:
            with Path(log.name).open() as stream:
                relay = subprocess.Popen(["tee", str(console_log)], stdin=subprocess.PIPE)
                process = None
                pending = ""
                try:
                    process = subprocess.Popen(
                        [*command, "--json-log-path", log.name],
                        stdout=relay.stdin,
                        stderr=subprocess.STDOUT,
                    )
                    relay.stdin.close()
                    while True:
                        finished = process.poll() is not None
                        pending += stream.read()
                        lines = pending.split("\n")
                        pending = lines.pop()
                        for line in lines:
                            if line.strip():
                                consume(line)
                        if finished:
                            break
                        time.sleep(0.05)
                    returncode = process.wait()
                    if returncode:
                        report_error(
                            f"Nix exited with status {returncode} in {pass_name}/{phase}. Log: {log_path}",
                            time.monotonic(),
                        )
                finally:
                    relay.stdin.close()
                    if process is not None and process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                    try:
                        relay_status = relay.wait(timeout=10)
                        if relay_status:
                            raise RuntimeError(f"Build log capture exited with status {relay_status}: {log_path}")
                    except Exception as error:
                        relay.kill()
                        relay.wait()
                        collection_error = error
                        record(state, {**context, "kind": "evidence-error", "error": str(error)})
                        print(f"Build log capture failed: {error}", flush=True)
                    if has_vm:
                        try:
                            collect_vm_evidence(active_entries, state, context)
                        except Exception as error:
                            collection_error = error
                            record(state, {**context, "kind": "evidence-error", "error": str(error)})
                            print(f"VM evidence collection failed: {error}", flush=True)

    end = time.monotonic()
    realized = valid_paths([path for entry in active_entries for path in entry["outputs"]])
    batch = {
        **context,
        "kind": "build",
        "started": started,
        "seconds": end - start,
        "returncode": returncode,
        "command": command,
        "log": str(log_path),
    }
    if first_error:
        batch["afterErrorSeconds"] = batch["seconds"] - first_error["seconds"]
    if returncode and diagnostics:
        batch["diagnostic"] = build_diagnostic(diagnostics)
    if collection_error:
        batch["evidenceError"] = str(collection_error)
    if returncode < 0:
        batch["signal"] = signal.Signals(-returncode).name

    for activity in activities:
        record(
            state,
            {
                **context,
                "kind": "activity",
                "source": "build" if activity["type"] == BUILD else "restore",
                "path": activity["path"],
                "finished": "stop" in activity,
                "seconds": activity.get("stop", end) - activity["start"],
            },
        )

    any_dependency_built = any(a["type"] == BUILD for a in activities)
    for entry in entries:
        entry_key = (entry["drv"], tuple(sorted(entry.get("outputs") or ())))
        if entry_key in bypassed_entries:
            result = {
                **context,
                "kind": "target",
                **entry,
                "source": "cache restored",
                "success": True,
                "buildSeconds": None,
                "restoreSeconds": bypassed_entries[entry_key],
            }
            record_target(state, result, upgrade, previous)
            continue

        raw = execution(entry)
        outputs_set = set(raw["outputs"])
        all_realized = set(entry["outputs"]) <= realized
        built = [a for a in activities if a["type"] == BUILD and a["path"] == raw["drv"]]
        restored = [a for a in activities if a["type"] == SUBSTITUTE and a["path"] in outputs_set]

        if all_realized:
            if built:
                source = "executed"
            elif restored:
                source = "cache restored"
            elif outputs_set <= present_before:
                source = "local reuse"
            elif returncode == 0:
                source = "concurrent reuse"
            else:
                source = "failed"
        else:
            if built or restored or not any_dependency_built or outputs_set <= present_before:
                source = "failed"
            else:
                # Prerequisite dependency failed before this derivation started building.
                source = "skipped"

        target_success = bool(all_realized and (returncode == 0 or built or restored or outputs_set <= present_before))
        if not all_realized:
            target_success = False

        result = {
            **context,
            "kind": "target",
            **entry,
            "source": source,
            "success": target_success,
            "buildSeconds": sum(a.get("stop", end) - a["start"] for a in built) if built else None,
            "restoreSeconds": sum(a.get("stop", end) - a["start"] for a in restored) if restored else None,
        }
        try:
            record_target(state, result, upgrade, previous)
        except RuntimeError:
            if returncode:
                record(state, batch)
            raise

    record(state, batch)
    if returncode:
        reason = batch.get("signal", f"exit {returncode}")
        error = RuntimeError(f"{pass_name}/{phase}: nix build failed ({reason}); see the diagnostics artifact")
        if collection_error:
            error.add_note("Collecting build diagnostics: " + str(collection_error))
        raise error
    if collection_error:
        raise collection_error


def publication(state, manifest, *, publish, signing_key_file, group_name=None):
    if not publish or (manifest.get("cache") or {}).get("mode") != "incremental":
        return nullcontext()
    # Host-side report and update commands run without the CI cryptography package.
    if __package__:
        from .cache import publishing
    else:
        from cache import publishing
    return publishing(state, signing_key_file=signing_key_file, group_name=group_name)


def build_group(
    *, state, group_name, pass_name="candidate", jobs=None, github_actions=False,
    publish=False, signing_key_file=None,
):
    state = Path(state).resolve()
    manifest = load_manifest(state)
    group = next((g for g in manifest.get("groups", []) if g["name"] == group_name), None)
    if group is None:
        available = ", ".join(g["name"] for g in manifest.get("groups", [])) or "(none)"
        raise RuntimeError(f"Unknown build group '{group_name}'; available groups: {available}")
    is_vm = group.get("vm") is not None
    entries = [
        {**entry, "vm": True} if is_vm else entry
        for entry in group.get("entries", [])
    ]
    effective_jobs = jobs if jobs is not None else group.get("maxJobs")
    kvm = bool(group.get("kvm", False))
    with publication(
        state, manifest, publish=publish, signing_key_file=signing_key_file, group_name=group_name,
    ):
        run_build(
            entries,
            state=state,
            phase=group_name,
            pass_name=pass_name,
            jobs=effective_jobs,
            kvm=kvm,
            github_actions=github_actions,
            upgrade=manifest.get("upgrade"),
        )


def link_job_outputs(state, manifest=None):
    """Create atomic symlinks at <state>/jobs/<name> for realized manifest entries."""
    state = Path(state).resolve()
    manifest = manifest if manifest is not None else load_manifest(state)
    jobs_dir = state / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    ordered_groups = [
        *(g for g in manifest.get("groups", []) if g.get("name") == "private"),
        *(g for g in manifest.get("groups", []) if g.get("name") != "private"),
    ]
    all_entries = [
        *(entry for group in ordered_groups for entry in group.get("entries", [])),
        *(manifest.get("exportTargets") or []),
    ]
    candidates = [
        entry["outputs"][0]
        for entry in all_entries
        if entry.get("name") and "/" not in entry["name"] and entry.get("outputs")
    ]
    realized = valid_paths(sorted(set(candidates)))
    for entry in all_entries:
        name = entry.get("name")
        outputs = entry.get("outputs") or []
        if not name or "/" in name or not outputs or outputs[0] not in realized:
            continue
        link_path = jobs_dir / name
        temp_link = jobs_dir / f".{name}.{uuid.uuid4().hex}.tmp"
        temp_link.symlink_to(outputs[0])
        temp_link.replace(link_path)


def prepare_exports(*, state, project_dir=None, override_inputs=None):
    """Substitute cached exportJobs directly and instantiate/build only uncached export targets."""
    try:
        from .evaluate import flake_ref_for, instantiate_job_pairs, normalize_override_inputs
    except ImportError:
        from evaluate import flake_ref_for, instantiate_job_pairs, normalize_override_inputs

    state = Path(state).resolve()
    if not has_manifest(state):
        raise RuntimeError(f"CI manifest not found in {state}")
    manifest = load_manifest(state)
    export_targets = list(manifest.get("exportTargets") or [])
    if not export_targets:
        link_job_outputs(state, manifest)
        return []

    all_outputs = sorted({
        out
        for item in export_targets
        for out in (item.get("outputs") or [])
    })
    already_valid = valid_paths(all_outputs)
    pending_outputs = sorted(set(all_outputs) - already_valid)
    if pending_outputs:
        available, _ = probe_available_outputs(pending_outputs)
        substitutable = sorted(set(pending_outputs) & available)
        if substitutable:
            subprocess.run(
                ["nix", "build", "--no-link", "--max-jobs", "0", "--keep-going", *substitutable],
                capture_output=True,
                text=True,
            )

    now_valid = valid_paths(all_outputs)
    missing_targets = [
        item
        for item in export_targets
        if not (set(item.get("outputs") or []) <= now_valid)
    ]
    if missing_targets:
        raw_project_dir = project_dir if project_dir is not None else manifest.get("projectDir")
        if not raw_project_dir:
            raise RuntimeError(f"Project directory missing from arguments and {state / 'manifest.json'}")
        effective_project_dir = Path(raw_project_dir).resolve()
        overrides = normalize_override_inputs(
            override_inputs if override_inputs else manifest.get("overrideInputs")
        )
        flake_ref = flake_ref_for(effective_project_dir)
        scope = manifest.get("scope")
        if not scope:
            raise RuntimeError(f"Scope missing from {state / 'manifest.json'}")
        instantiate_job_pairs(
            project_dir=effective_project_dir,
            flake_ref=flake_ref,
            scope=scope,
            pairs=[(item["name"], item["drv"]) for item in missing_targets],
            overrides=overrides,
            upgrade=manifest.get("upgrade"),
        )
        subprocess.run(
            [
                "nix",
                "build",
                "--no-link",
                "--print-build-logs",
                *(item["drv"] + "^*" for item in missing_targets),
            ],
            check=True,
        )

    still_missing = sorted(set(all_outputs) - valid_paths(all_outputs))
    if still_missing:
        raise RuntimeError(f"Failed to realize exportJobs outputs: {still_missing}")
    link_job_outputs(state, manifest)
    return all_outputs


def run_all_groups(
    *,
    state,
    pass_name="candidate",
    publish=False,
    signing_key_file=None,
    plan_vms_path=None,
    github_actions=False,
    mode="non-vm",
):
    """Keep Stage 1 publication active through verification and fallback driver builds."""
    if mode != "non-vm":
        raise ValueError(f"Unsupported run-groups mode: {mode!r}")
    state = Path(state).resolve()
    manifest = load_manifest(state)
    non_vm_groups = [group for group in manifest.get("groups", []) if group.get("vm") is None]
    with publication(state, manifest, publish=publish, signing_key_file=signing_key_file):
        for group in non_vm_groups:
            build_group(
                state=state,
                group_name=group["name"],
                pass_name=pass_name,
                github_actions=github_actions,
            )
            link_job_outputs(state, manifest)
        if any(group.get("entries") for group in non_vm_groups):
            verify_results(state, pass_name, include_vms=False)
        if plan_vms_path is not None:
            return plan_vms(state=state, pass_name=pass_name, output_json=plan_vms_path)
