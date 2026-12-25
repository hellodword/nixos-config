#!/usr/bin/env python3
"""Evaluate outputs.lib.ci contracts via pure flake installables, explain policies, and verify scopes."""

from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import platform
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse

try:
    from .report import has_manifest, load_manifest, record, render, upgrade_declarations, utc_now, verify_results
except ImportError:
    from report import has_manifest, load_manifest, record, render, upgrade_declarations, utc_now, verify_results

SANITIZED_NIXPKGS_VARS = (
    "NIXPKGS_ALLOW_BROKEN",
    "NIXPKGS_ALLOW_INSECURE",
    "NIXPKGS_ALLOW_UNFREE",
    "NIXPKGS_ALLOW_UNSUPPORTED_SYSTEM",
)


@contextmanager
def sanitized_nixpkgs_env(base_env=None):
    """Isolate flake evaluation from ambient host nixpkgs user settings."""
    with tempfile.TemporaryDirectory(prefix="nix-ci-nixpkgs-cfg-") as cfg_dir:
        empty_cfg = Path(cfg_dir) / "config.nix"
        empty_cfg.write_text("{}\n", encoding="utf-8")
        env = dict(os.environ if base_env is None else base_env)
        for key in SANITIZED_NIXPKGS_VARS:
            env.pop(key, None)
        env["NIXPKGS_CONFIG"] = str(empty_cfg)
        yield env


def default_system():
    return {
        "x86_64": "x86_64-linux",
        "aarch64": "aarch64-linux",
        "arm64": "aarch64-linux",
    }.get(platform.machine(), "x86_64-linux")


def flake_ref_for(project_dir):
    resolved = Path(project_dir).resolve()
    if (resolved / ".git").exists():
        return f"git+file://{resolved}"
    if (resolved / "flake.nix").is_file():
        tracked = subprocess.run(
            ["git", "-C", str(resolved), "ls-files", "--error-unmatch", "flake.nix"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if tracked.returncode == 0:
            top = subprocess.run(
                ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            if top.returncode == 0 and top.stdout.strip():
                toplevel = Path(top.stdout.strip()).resolve()
                if toplevel == resolved:
                    return f"git+file://{toplevel}"
                rel_subpath = resolved.relative_to(toplevel).as_posix()
                quoted = urllib.parse.quote(rel_subpath, safe="/")
                return f"git+file://{toplevel}?dir={quoted}"
    return f"path:{resolved}"


def normalize_override_inputs(override_inputs=None):
    normalized = []
    for pair in override_inputs or ():
        if len(pair) != 2 or not pair[0] or not pair[1]:
            raise ValueError(f"Invalid --override-input pair: {pair!r}")
        normalized.append((str(pair[0]), str(pair[1])))
    return normalized


def nix_lock_and_override_flags(override_inputs=None, *, for_eval_jobs=False):
    overrides = normalize_override_inputs(override_inputs)
    flags = []
    if not for_eval_jobs:
        flags.append("--no-write-lock-file" if overrides else "--no-update-lock-file")
    for input_name, target_ref in overrides:
        flags.extend(["--override-input", input_name, target_ref])
    return flags


def eval_flake_json(project_dir, attribute, *, override_inputs=None, apply_expr=None, eval_env=None):
    project_dir = Path(project_dir).resolve()
    flake_ref = flake_ref_for(project_dir)
    installable = f"{flake_ref}#{attribute}"
    command = [
        "nix",
        "eval",
        "--json",
        *nix_lock_and_override_flags(override_inputs),
        installable,
    ]
    if apply_expr:
        command.extend(["--apply", apply_expr])

    env_ctx = nullcontext(eval_env) if eval_env is not None else sanitized_nixpkgs_env()
    with env_ctx as active_env:
        result = subprocess.run(
            command,
            cwd=project_dir,
            env=active_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        raise RuntimeError(f"Failed to evaluate {installable} (exit {result.returncode}):\n{detail}")
    return json.loads(result.stdout)


def load_ci_metadata(project_dir, *, override_inputs=None, eval_env=None):
    metadata = eval_flake_json(
        project_dir,
        "lib.ci.metadata",
        override_inputs=override_inputs,
        eval_env=eval_env,
    )
    schema_version = metadata.get("schemaVersion")
    if schema_version != 1:
        raise RuntimeError(f"Unsupported lib.ci.schemaVersion: {schema_version!r}")
    return metadata


def resolve_scope(metadata, scope=None):
    scopes = metadata.get("scopes") or {}
    available = sorted(scopes.keys())
    if not available:
        raise RuntimeError("lib.ci defines no scopes")
    selected = scope or metadata.get("defaultScope")
    if not selected or selected not in scopes:
        raise RuntimeError(f"Unknown CI scope '{selected}'; available scopes: {', '.join(available)}")
    return selected


def format_explain(metadata, *, project_dir=None):
    lines = []
    header = "Nix CI Contract Overview (lib.ci schema v1)"
    if project_dir is not None:
        header += f" — {Path(project_dir).resolve()}"
    lines.append(header)
    lines.append("=" * len(header))

    default_scope = metadata.get("defaultScope")
    scopes = metadata.get("scopes") or {}
    lines.append("")
    lines.append(f"Scopes (default: {default_scope}):")
    for scope_name in sorted(scopes):
        scope = scopes[scope_name]
        marker = " [default]" if scope_name == default_scope else ""
        lines.append(f"  - {scope_name}{marker} ({scope.get('system', 'x86_64-linux')})")
        if desc := scope.get("description"):
            lines.append(f"      Description: {desc}")
        build_groups = scope.get("buildGroups") or []
        lines.append(f"      Build groups: {', '.join(build_groups) if build_groups else 'none'}")
        vm_groups = scope.get("vmGroups") or []
        vm_checks = scope.get("vmGroupChecks") or {}
        if vm_groups:
            rendered_vms = []
            for vm_group in vm_groups:
                checks = vm_checks.get(vm_group) or []
                if checks and checks != [vm_group]:
                    rendered_vms.append(f"{vm_group} [{', '.join(checks)}]")
                else:
                    rendered_vms.append(vm_group)
            lines.append(f"      VM groups: {', '.join(rendered_vms)}")
        else:
            lines.append("      VM groups: none")
        exports = scope.get("exportJobs") or []
        lines.append(f"      Exported jobs: {', '.join(exports) if exports else 'none'}")
        cache = scope.get("cache")
        if cache:
            lines.append(
                f"      Cache target: {cache.get('registry', 'ghcr.io')}/{cache['repository']} "
                f"({cache['publicKey']})"
            )
            if private := cache.get("private"):
                lines.append(
                    f"      Private cache target: {private['registry']}/{private['repository']} "
                    f"({private['publicKey']})"
                )
            subs = cache.get("readSubstituters") or []
            lines.append(f"      Substituters: {', '.join(subs) if subs else 'none'}")
        else:
            lines.append("      Cache target: disabled")

    update = metadata.get("update") or {}
    lanes_list = update.get("lanesList") or []
    lines.append("")
    lines.append("Update Lanes (in execution order):")
    if not lanes_list:
        lines.append("  (none — all direct inputs are classified as manual)")
    else:
        for index, lane in enumerate(lanes_list, start=1):
            lines.append(f"  {index}. {lane['name']} (verification scope: {lane['scope']})")
            if desc := lane.get("description"):
                lines.append(f"      Description: {desc}")
            lines.append("      Update commands:")
            for target in lane.get("targets") or []:
                flake_rel = target.get("flake") or "."
                inputs = list(target.get("inputs") or [])
                cmd = ["nix", "flake", "update", "--refresh", *inputs]
                if flake_rel != ".":
                    cmd.extend(["--flake", flake_rel])
                lines.append(f"        $ {' '.join(cmd)}")
            lockfiles = lane.get("allowedLockfiles") or []
            lines.append(f"      Lockfiles touched: {', '.join(lockfiles)}")
            ignore_only = lane.get("ignoreOnlyInputs") or []
            lines.append(
                f"      ignoreOnlyInputs: {', '.join(ignore_only) if ignore_only else 'none'}"
            )
            lines.append(f"      Commit title: {lane['commitTitle']}")
            lines.append(f"      Branch prefix: {lane['branchPrefix']}")

    lines.append("")
    lines.append("Followed Inputs (updated automatically with target):")
    followed = list(update.get("followedInputs") or [])
    sub_followed = update.get("subflakeFollowedInputs") or {}
    any_followed = False
    for item in followed:
        any_followed = True
        lines.append(f"  - {item['name']} -> {item['follows']}")
    for sub_key in sorted(sub_followed):
        for item in sub_followed[sub_key] or []:
            any_followed = True
            lines.append(f"  - {sub_key}: {item['name']} -> {item['follows']}")
    if not any_followed:
        lines.append("  (none)")

    lines.append("")
    lines.append("Manual Inputs (excluded from automated lanes):")
    manual_root = list(update.get("manualInputs") or [])
    sub_manual = update.get("subflakeManualInputs") or {}
    lines.append(f"  - root (.): {', '.join(manual_root) if manual_root else 'none'}")
    for sub_key in sorted(sub_manual):
        entries = sub_manual[sub_key] or []
        lines.append(f"  - {sub_key}: {', '.join(entries) if entries else 'none'}")

    lines.append("")
    lines.append("Update Decision Rules:")
    lines.append(
        "  - Ignored (no candidate commit, exit 0, changed=false): "
        "no tracked files changed, or only ignoreOnlyInputs snapshot revisions "
        "(rev / narHash / lastModified / revCount) changed in flake.lock."
    )
    lines.append(
        "  - Error (non-zero exit): "
        "modified/untracked files outside allowedLockfiles; flake check, manifest eval, lint, "
        "build group, VM suite, or cache drain failure; or remote target branch advanced past "
        "candidate base during verification."
    )
    lines.append(
        "  - Commit & Merge (changed=true, merged=true): "
        "substantive lockfile updates create a candidate commit, pass full target scope verification, "
        "open a pull request from <branchPrefix>-<run>-<attempt>, and atomically fast-forward the "
        "target default branch (force=false)."
    )
    return "\n".join(lines) + "\n"


def explain_project(*, project_dir, override_inputs=None, as_json=False):
    project_dir = Path(project_dir).resolve()
    metadata = load_ci_metadata(project_dir, override_inputs=override_inputs)
    if as_json:
        print(json.dumps(metadata, indent=2))
    else:
        print(format_explain(metadata, project_dir=project_dir), end="")
    return metadata


def progress(state, started, completed, total):
    event = {
        "kind": "evaluation-progress",
        "time": utc_now(),
        "seconds": time.monotonic() - started,
        "completed": completed,
        "total": total,
    }
    samples = Path(state) / "resources.jsonl"
    if samples.exists():
        lines = samples.read_bytes().split(b"\n")[:-1]
        if lines:
            event["resources"] = json.loads(lines[-1])
    else:
        memory = {
            line.split()[0].rstrip(":"): int(line.split()[1]) * 1024
            for line in Path("/proc/meminfo").read_text().splitlines()
            if len(line.split()) == 3
        }
        event["memoryAvailable"] = memory["MemAvailable"]
    print(json.dumps(event), flush=True)


def evaluate_jobs(command, expected, state, cwd=None, env=None):
    """Evaluate derivations through nix-eval-jobs and fail on any attribute error or missing output."""
    state = Path(state)
    results, failures = {}, []
    started = time.monotonic()
    next_progress = started + 60
    state.mkdir(parents=True, exist_ok=True)
    with (state / "evaluation.jsonl").open("wb") as evidence, selectors.DefaultSelector() as selector:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            start_new_session=True,
            cwd=cwd,
            env=env,
        )
        selector.register(process.stdout, selectors.EVENT_READ)
        pending = b""

        def consume(line):
            evidence.write(line + b"\n")
            evidence.flush()
            item = json.loads(line)
            name = item.get("attr")
            error = item.get("error")
            if (
                error
                or not item.get("drvPath")
                or not item.get("outputs")
                or not all(item["outputs"].values())
            ):
                failures.append(name or "unknown attribute")
            elif expected is not None and (name not in expected or name in results):
                raise RuntimeError(f"Unexpected or duplicate evaluation result: {name}")
            elif name in results:
                raise RuntimeError(f"Duplicate evaluation result: {name}")
            else:
                results[name] = item
            stats = item.get("stats", {})
            record(
                state,
                {
                    "kind": "evaluation",
                    "name": name,
                    "success": not error and name in results,
                    "seconds": stats.get("wallMs", 0) / 1000,
                    "stats": stats,
                },
            )
            print(
                f"Evaluated {name}: {'failed' if name not in results else 'success'} "
                f"({stats.get('wallMs', 0) / 1000:.1f}s)",
                flush=True,
            )

        try:
            while selector.get_map():
                for key, _ in selector.select(timeout=max(0, next_progress - time.monotonic())):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    pending += chunk
                    lines = pending.split(b"\n")
                    pending = lines.pop()
                    for line in lines:
                        if line.strip():
                            consume(line)
                if time.monotonic() >= next_progress:
                    progress(state, started, len(results), len(expected) if expected is not None else 0)
                    next_progress = time.monotonic() + 60
            if pending.strip():
                consume(pending)
            returncode = process.wait()
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
            process.stdout.close()
    missing = (set(expected) - results.keys()) if expected is not None else set()
    if returncode or failures or missing:
        raise RuntimeError(
            f"Inventory evaluation failed (exit {returncode}); "
            f"failed or missing: {', '.join(sorted(missing | set(failures)))}; "
            "see evaluation.jsonl"
        )
    return results


def scope_attribute(scope, upgrade):
    return f"lib.ci.{'upgradeScopes' if upgrade else 'scopes'}.{scope}"


def check_candidate(project_dir, head, overrides):
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=project_dir, text=True).strip()
    if overrides or actual != head or subprocess.run(
        ["git", "diff", "--quiet", "HEAD", "--"], cwd=project_dir,
    ).returncode:
        raise RuntimeError("Upgrade evaluation requires the clean candidate checkout without input overrides")


def evaluate_manifest(*, project_dir, state, scope=None, override_inputs=None, upgrade=False):
    project_dir = Path(project_dir).resolve()
    state = Path(state).resolve()
    overrides = normalize_override_inputs(override_inputs)
    flake_ref = flake_ref_for(project_dir)
    state.mkdir(parents=True, exist_ok=True)
    destination = state / "manifest.json"
    destination.unlink(missing_ok=True)

    started, start = utc_now(), time.monotonic()
    status = 1
    try:
        if upgrade:
            candidate = json.loads((state / "update/update.json").read_text())
            check_candidate(project_dir, candidate["head"], overrides)
        with sanitized_nixpkgs_env() as eval_env:
            metadata = load_ci_metadata(
                project_dir,
                override_inputs=overrides,
                eval_env=eval_env,
            )
            selected_scope = resolve_scope(metadata, scope)
            scope_meta = metadata["scopes"][selected_scope]
            system = scope_meta.get("system") or default_system()
            scope_attr = scope_attribute(selected_scope, upgrade)
            if upgrade:
                lane = metadata["update"]["lanes"][candidate["lane"]]
                if lane["scope"] != selected_scope or candidate["scope"] != selected_scope:
                    raise RuntimeError("Upgrade scope does not match the prepared candidate")

            job_names = set(
                eval_flake_json(
                    project_dir,
                    f"{scope_attr}.jobs",
                    override_inputs=overrides,
                    apply_expr="builtins.attrNames",
                    eval_env=eval_env,
                )
            )
            plan = eval_flake_json(
                project_dir,
                scope_attr if upgrade else f"{scope_attr}.groups",
                apply_expr="s: { inherit (s) groups; prechecks = s.prechecks or {}; }" if upgrade else None,
                override_inputs=overrides,
                eval_env=eval_env,
            )
            raw_groups = plan["groups"] if upgrade else plan
            results = evaluate_jobs(
                [
                    "nix-eval-jobs",
                    "--workers",
                    "2",
                    "--max-memory-size",
                    "5120",
                    *(["--apply", "drv: { warnings = drv.upgradeWarnings or null; }"] if upgrade else []),
                    *nix_lock_and_override_flags(overrides, for_eval_jobs=True),
                    "--flake",
                    f"{flake_ref}#{scope_attr}.jobs",
                ],
                job_names,
                state,
                cwd=project_dir,
                env=eval_env,
            )
            cache_config = eval_flake_json(
                project_dir,
                f"{scope_attr}.cache",
                override_inputs=overrides,
                eval_env=eval_env,
            )

        export_jobs = list(scope_meta.get("exportJobs") or [])
        export_targets = []
        for export_name in export_jobs:
            if export_name not in results:
                raise RuntimeError(
                    f"Scope '{selected_scope}' exportJobs references unknown job '{export_name}'"
                )
            evaluated_export = results[export_name]
            export_targets.append({
                "name": export_name,
                "drv": evaluated_export["drvPath"],
                "outputs": list(evaluated_export["outputs"].values()),
            })

        private_builds = []
        if cache_config is not None:
            private_builds = list(cache_config.get("privateBuilds") or [])

        resolved_groups = []
        if private_builds:
            resolved_groups.append({
                "name": "private",
                "vm": None,
                "kvm": False,
                "maxJobs": 1,
                "entries": [
                    {
                        "name": item["name"],
                        "drv": item["drv"],
                        "outputs": item["outputs"],
                        "vm": False,
                    }
                    for item in private_builds
                ],
            })

        for group in raw_groups:
            group_name = group["name"]
            group_vm = group.get("vm")
            entries = []
            for job_ref in group.get("jobs", []):
                if isinstance(job_ref, dict):
                    target_name = job_ref["job"]
                    prepares_name = job_ref.get("prepares")
                else:
                    target_name = job_ref
                    prepares_name = None
                if target_name not in results:
                    raise RuntimeError(
                        f"Group '{group_name}' references unknown job '{target_name}'"
                    )
                evaluated = results[target_name]
                entry_item = {
                    "name": target_name,
                    "drv": evaluated["drvPath"],
                    "outputs": list(evaluated["outputs"].values()),
                    "vm": bool(group_vm),
                }
                if prepares_name is not None:
                    if prepares_name not in results:
                        raise RuntimeError(
                            f"Job '{target_name}' in group '{group_name}' prepares unknown job '{prepares_name}'"
                        )
                    prepared_eval = results[prepares_name]
                    entry_item["prepares"] = {
                        "name": prepares_name,
                        "drv": prepared_eval["drvPath"],
                        "outputs": list(prepared_eval["outputs"].values()),
                    }
                entries.append(entry_item)
            resolved_groups.append({
                "name": group_name,
                "vm": group_vm,
                "kvm": bool(group.get("kvm", False)),
                "maxJobs": group.get("maxJobs", 1),
                "entries": entries,
            })

        roots = sorted(
            {
                entry["drv"]
                for group in resolved_groups
                for entry in group["entries"]
            }
            | {item["drv"] for item in export_targets}
        )

        manifest_payload = {
            "projectDir": str(project_dir),
            "flakeRef": flake_ref,
            "overrideInputs": [[name, ref] for name, ref in overrides],
            "scope": selected_scope,
            "system": system,
            "exportJobs": export_jobs,
            "exportTargets": export_targets,
            "groups": resolved_groups,
            "roots": roots,
            "cache": cache_config,
        }
        if upgrade:
            manifest_payload["upgrade"] = {
                "head": candidate["head"], "lane": candidate["lane"],
                "prechecks": plan["prechecks"],
                "warnings": upgrade_declarations(manifest_payload, results.values()),
            }
        temporary = destination.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(manifest_payload, indent=2) + "\n")
        temporary.replace(destination)
        status = 0
        print(
            f"Manifest written: {destination} (scope '{selected_scope}', {len(results)} evaluated jobs)",
            flush=True,
        )
        return manifest_payload
    finally:
        record(
            state,
            {
                "kind": "phase",
                "phase": "evaluate",
                **({"prechecks": plan["prechecks"]} if upgrade and status == 0 else {}),
                "started": started,
                "seconds": time.monotonic() - start,
                "returncode": status,
            },
        )


def instantiate_job_pairs(*, project_dir, flake_ref, scope, pairs, overrides, upgrade=None):
    """Instantiate missing job derivations in /nix/store and verify content-addressed .drv parity."""
    try:
        from .build import valid_paths
    except ImportError:
        from build import valid_paths

    deduped_pairs = list(dict.fromkeys((name, drv) for name, drv in pairs if name and drv))
    if not deduped_pairs:
        return []
    target_drvs = [drv for _, drv in deduped_pairs]
    existing = set() if upgrade else valid_paths(sorted(set(target_drvs)))
    missing_pairs = [(name, drv) for name, drv in deduped_pairs if drv not in existing]
    if missing_pairs:
        if upgrade:
            check_candidate(project_dir, upgrade["head"], overrides)
        scope_attr = scope_attribute(scope, upgrade)
        installables = [
            f"{flake_ref}#{scope_attr}.jobs.{name}"
            for name, _ in missing_pairs
        ]
        command = [
            "nix",
            "path-info",
            "--derivation",
            *nix_lock_and_override_flags(overrides),
            *installables,
        ]
        with sanitized_nixpkgs_env() as eval_env:
            result = subprocess.run(
                command,
                cwd=project_dir,
                env=eval_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        if result.returncode != 0:
            detail = (result.stderr or "").strip()
            raise RuntimeError(
                f"Failed to instantiate derivations for scope '{scope}' (exit {result.returncode}):\n{detail}"
            )
        actual_drvs = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        expected_set = {drv for _, drv in missing_pairs}
        actual_set = set(actual_drvs)
        if actual_set != expected_set:
            missing_expected = sorted(expected_set - actual_set)
            unexpected_actual = sorted(actual_set - expected_set)
            raise RuntimeError(
                "Instantiated derivations do not match manifest.json "
                f"(missing expected: {missing_expected}; unexpected actual: {unexpected_actual})"
            )
        still_invalid = sorted(expected_set - valid_paths(sorted(expected_set)))
        if still_invalid:
            raise RuntimeError(
                f"Derivations remain invalid in /nix/store after instantiation: {still_invalid}"
            )
    return list(dict.fromkeys(target_drvs))


def instantiate_targets(
    *,
    state,
    project_dir=None,
    group_name=None,
    exports=False,
    override_inputs=None,
):
    """Instantiate missing .drv graphs in /nix/store for a single manifest group or declared exportJobs."""
    try:
        from .build import valid_paths
    except ImportError:
        from build import valid_paths

    if not ((group_name is not None) ^ bool(exports)):
        raise ValueError("instantiate_targets requires exactly one of group_name or exports=True")

    state = Path(state).resolve()
    if not has_manifest(state):
        raise RuntimeError(f"CI manifest not found in {state}")
    manifest = load_manifest(state)
    upgrade = manifest.get("upgrade")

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

    if group_name is not None:
        group = next((g for g in manifest.get("groups", []) if g.get("name") == group_name), None)
        if group is None:
            available = ", ".join(g["name"] for g in manifest.get("groups", [])) or "(none)"
            raise RuntimeError(f"Unknown build group '{group_name}'; available groups: {available}")
        if group_name == "private":
            expected_drvs = sorted({e["drv"] for e in group.get("entries", []) if e.get("drv")})
            if set(expected_drvs) - valid_paths(expected_drvs):
                private_items = eval_flake_json(
                    effective_project_dir,
                    f"{scope_attribute(scope, upgrade)}.cache.privateBuilds",
                    override_inputs=overrides,
                )
                actual_drvs = {item["drv"] for item in (private_items or []) if item.get("drv")}
                if actual_drvs != set(expected_drvs):
                    raise RuntimeError(
                        "Instantiated privateBuilds derivations do not match manifest.json "
                        f"(missing expected: {sorted(set(expected_drvs) - actual_drvs)}; "
                        f"unexpected actual: {sorted(actual_drvs - set(expected_drvs))})"
                    )
                still_invalid = sorted(set(expected_drvs) - valid_paths(expected_drvs))
                if still_invalid:
                    raise RuntimeError(
                        f"Private derivations remain invalid in /nix/store after instantiation: {still_invalid}"
                    )
            return expected_drvs

        pairs = []
        for entry in group.get("entries", []):
            if entry.get("name") and entry.get("drv"):
                pairs.append((entry["name"], entry["drv"]))
            prep = entry.get("prepares")
            if prep and prep.get("name") and prep.get("drv"):
                pairs.append((prep["name"], prep["drv"]))
        instantiated = instantiate_job_pairs(
            project_dir=effective_project_dir,
            flake_ref=flake_ref,
            scope=scope,
            pairs=pairs,
            overrides=overrides,
            upgrade=upgrade,
        )
        if upgrade:
            for entry in group["entries"]:
                outputs = subprocess.check_output(
                    ["nix-store", "--query", "--outputs", entry["drv"]], text=True,
                ).splitlines()
                if sorted(outputs) != sorted(entry["outputs"]):
                    raise RuntimeError(f"Candidate outputs differ from manifest for {entry['name']}")
        return instantiated

    pairs = [
        (item["name"], item["drv"])
        for item in (manifest.get("exportTargets") or [])
        if item.get("name") and item.get("drv")
    ]
    return instantiate_job_pairs(
        project_dir=effective_project_dir,
        flake_ref=flake_ref,
        scope=scope,
        pairs=pairs,
        overrides=overrides,
        upgrade=upgrade,
    )


def kvm_available():
    kvm_path = Path("/dev/kvm")
    return kvm_path.exists() and os.access(kvm_path, os.R_OK | os.W_OK)


def require_kvm_access():
    if not kvm_available():
        raise RuntimeError(
            "Local VM execution requires read/write access to /dev/kvm, which is unavailable; "
            "enable KVM or pass --skip-vms to verify non-VM targets only."
        )


def verify_project(
    *,
    project_dir,
    scope=None,
    state=None,
    override_inputs=None,
    skip_vms=False,
    jobs=None,
):
    """Run single-track local verification: flake check, manifest evaluation, build groups, and summary."""
    try:
        from .build import build_group, link_job_outputs, resolve_prepared_entries
    except ImportError:
        from build import build_group, link_job_outputs, resolve_prepared_entries

    project_dir = Path(project_dir).resolve()
    overrides = normalize_override_inputs(override_inputs)
    flake_ref = flake_ref_for(project_dir)

    temp_dir = (
        Path(tempfile.mkdtemp(prefix="nix-ci-verify-")).resolve()
        if state is None
        else None
    )
    state_dir = temp_dir if temp_dir is not None else Path(state).resolve()
    state_dir.mkdir(parents=True, exist_ok=True)

    try:
        check_started, check_start = utc_now(), time.monotonic()
        check_rc = 1
        try:
            with sanitized_nixpkgs_env() as eval_env:
                check_cmd = [
                    "nix",
                    "flake",
                    "check",
                    "--no-build",
                    *nix_lock_and_override_flags(overrides),
                    flake_ref,
                ]
                result = subprocess.run(check_cmd, cwd=project_dir, env=eval_env)
                check_rc = result.returncode
                if check_rc != 0:
                    raise RuntimeError(f"nix flake check --no-build failed (exit {check_rc})")
        finally:
            record(
                state_dir,
                {
                    "kind": "phase",
                    "phase": "flake-check",
                    "started": check_started,
                    "seconds": time.monotonic() - check_start,
                    "returncode": check_rc,
                },
            )

        manifest = evaluate_manifest(
            project_dir=project_dir,
            state=state_dir,
            scope=scope,
            override_inputs=overrides,
        )

        groups = manifest.get("groups", [])
        vm_groups = [group for group in groups if group.get("vm") is not None]
        if not skip_vms and vm_groups:
            require_kvm_access()

        skipped_groups = []
        for group in groups:
            is_vm = group.get("vm") is not None
            if is_vm and skip_vms:
                continue
            entries = group.get("entries", [])
            is_driver_only = bool(entries) and all(entry.get("prepares") for entry in entries)
            if skip_vms and group.get("kvm") and is_driver_only and not kvm_available():
                skipped_groups.append(group["name"])
                continue
            if group.get("kvm"):
                active_entries, _, _ = resolve_prepared_entries(entries)
                if active_entries:
                    require_kvm_access()
            build_group(
                state=state_dir,
                group_name=group["name"],
                jobs=jobs,
            )
            link_job_outputs(state_dir, manifest)

        verify_results(state_dir, include_vms=not skip_vms, skip_groups=skipped_groups)

        summary = render(state_dir)
        print(summary, end="", flush=True)
    except BaseException as error:
        if temp_dir is not None:
            note = f"Diagnostics preserved at: {temp_dir}"
            print(note, file=sys.stderr, flush=True)
            if isinstance(error, Exception):
                error.add_note(note)
        raise
    if temp_dir is not None:
        shutil.rmtree(temp_dir, ignore_errors=True)
    return manifest
