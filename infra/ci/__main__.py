#!/usr/bin/env python3
"""Unified CLI entrypoint for shared Nix CI workflows (explain / verify / evaluate / build / cache / report / update)."""

import argparse
from pathlib import Path
import sys

# Allow execution both as `python3 -m infra.ci` and `python3 /path/to/infra/ci`.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from build import build_group, plan_vms, run_all_groups
    from evaluate import evaluate_manifest, explain_project, verify_project
    from report import cgroup_path, merge_timings, monitor, render, resource_sample, run_phase, verify_results
    from update import apply_bundle as update_apply, merge as update_merge, prepare as update_prepare
else:
    from .build import build_group, plan_vms, run_all_groups
    from .evaluate import evaluate_manifest, explain_project, verify_project
    from .report import cgroup_path, merge_timings, monitor, render, resource_sample, run_phase, verify_results
    from .update import apply_bundle as update_apply, merge as update_merge, prepare as update_prepare


def add_state_argument(parser, *, state_required=False):
    parser.add_argument(
        "--state",
        type=Path,
        required=state_required,
        default=argparse.SUPPRESS if not state_required else None,
        help="State and diagnostics directory",
    )


def add_project_arguments(parser, *, include_scope=True):
    parser.add_argument(
        "--project-dir",
        type=Path,
        default=Path("."),
        help="Consumer repository directory (default: current directory)",
    )
    if include_scope:
        parser.add_argument(
            "--scope",
            default=None,
            help="Named CI scope from outputs.lib.ci.scopes (default: outputs.lib.ci.defaultScope)",
        )
    parser.add_argument(
        "--override-input",
        dest="override_inputs",
        nargs=2,
        action="append",
        metavar=("INPUT", "REF"),
        default=[],
        help="Override a flake input in memory without modifying flake.lock on disk (repeatable)",
    )


def build_parser():
    parser = argparse.ArgumentParser(
        prog="nix-ci",
        description="Inspect lib.ci contracts, verify scopes, build groups, manage signed/delta caches, render reports, and run multi-lane flake updates.",
    )
    add_state_argument(parser, state_required=False)
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    # 1. explain
    explain_parser = subparsers.add_parser(
        "explain",
        help="Print a structured overview of outputs.lib.ci scopes, update lanes, input classification, and decision rules",
    )
    add_project_arguments(explain_parser, include_scope=False)
    explain_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit outputs.lib.ci.metadata as raw JSON",
    )

    # 2. verify
    verify_parser = subparsers.add_parser(
        "verify",
        help="Run single-track local verification (nix flake check --no-build, evaluate, build groups, verify, summary)",
    )
    add_state_argument(verify_parser, state_required=False)
    add_project_arguments(verify_parser, include_scope=True)
    verify_parser.add_argument(
        "--skip-vms",
        action="store_true",
        help="Skip VM groups during local verification",
    )
    verify_parser.add_argument(
        "--jobs",
        type=int,
        default=None,
        help="Override Nix --max-jobs concurrency",
    )

    # 3. evaluate
    eval_parser = subparsers.add_parser(
        "evaluate",
        help="Evaluate outputs.lib.ci.scopes.<scope> jobs and write manifest.json",
    )
    add_state_argument(eval_parser, state_required=False)
    add_project_arguments(eval_parser, include_scope=True)

    # 4. build
    bld_parser = subparsers.add_parser("build", help="Build an evaluated execution group")
    add_state_argument(bld_parser, state_required=False)
    bld_parser.add_argument("--group", required=True, help="Execution group name from manifest.json")
    bld_parser.add_argument("--pass-name", default="candidate", help="Verification pass label")
    bld_parser.add_argument("--jobs", type=int, help="Override Nix --max-jobs concurrency")
    bld_parser.add_argument("--github-actions", action="store_true", help="Emit ::error:: annotations")

    # 4b. run-groups
    groups_parser = subparsers.add_parser(
        "run-groups",
        help="Execute manifest groups (all or non-vm), link /ci/jobs outputs, verify targets, and drain cache",
    )
    add_state_argument(groups_parser, state_required=False)
    groups_parser.add_argument(
        "--mode",
        choices=["all", "non-vm"],
        default="all",
        help="Execute all groups (default) or only Stage 1 non-VM groups",
    )
    groups_parser.add_argument("--pass-name", default="candidate", help="Verification pass label")
    groups_parser.add_argument("--publish", action="store_true", help="Run incremental cache checkpoints")
    groups_parser.add_argument("--build-tmp", type=Path, default=None, help="Temporary build directory cleaned after VM groups")
    groups_parser.add_argument("--github-actions", action="store_true", help="Emit ::error:: annotations")

    # 4c. plan-vms
    plan_parser = subparsers.add_parser(
        "plan-vms",
        help="Check VM groups against local store and substituters, record cached groups, and emit uncached matrix",
    )
    add_state_argument(plan_parser, state_required=False)
    plan_parser.add_argument("--pass-name", default="candidate", help="Verification pass label")
    plan_parser.add_argument("--output-json", type=Path, default=None, help="Optional file path to write JSON plan")

    # 5. cache
    cache_parser = subparsers.add_parser(
        "cache",
        help="Configure substituters, publish signed OCI cache paths, or export/import store deltas",
    )
    add_state_argument(cache_parser, state_required=False)
    cache_parser.add_argument(
        "operation",
        choices=[
            "configure-client",
            "start",
            "serve",
            "checkpoint",
            "stop",
            "export-delta",
            "import-delta",
        ],
        help="Cache client, publication lifecycle, or intra-run delta operation",
    )
    cache_parser.add_argument("--phase", default="publication", help="Checkpoint or publication phase label")
    cache_parser.add_argument("--finish", action="store_true", help="Exit incremental publisher after checkpoint")
    cache_parser.add_argument("--no-ssl", action="store_true", help="Use plaintext HTTP when pushing to a local test registry")
    cache_parser.add_argument("--publish", action="store_true", help="Require target substituter availability")
    cache_parser.add_argument("--dest", type=Path, default=None, help="Destination directory for export-delta")
    cache_parser.add_argument("--src", type=Path, default=None, help="Source directory for import-delta")
    cache_parser.add_argument(
        "--include-group",
        dest="include_groups",
        action="append",
        default=None,
        help="Uncached VM group whose prepared driver closure to include in export-delta (repeatable)",
    )
    cache_parser.add_argument(
        "--include-exports",
        action="store_true",
        help="Include declared scope exportJobs outputs in export-delta",
    )

    # 6. report
    report_parser = subparsers.add_parser(
        "report",
        help="Sample resources, merge distributed timings, verify required targets, or render Markdown",
    )
    add_state_argument(report_parser, state_required=False)
    report_sub = report_parser.add_subparsers(dest="operation", required=True)

    for op in ("monitor", "sample", "verify", "summary"):
        op_parser = report_sub.add_parser(op)
        add_state_argument(op_parser, state_required=False)
        if op in ("monitor", "sample"):
            op_parser.add_argument("--container-pid", type=int, default=None)
        if op == "verify":
            op_parser.add_argument("--pass-name", default="candidate")

    merge_timings_parser = report_sub.add_parser(
        "merge-timings",
        help="Merge distributed Stage 2 timings.jsonl files into <state>/timings.jsonl",
    )
    add_state_argument(merge_timings_parser, state_required=False)
    merge_timings_parser.add_argument(
        "--from",
        dest="from_files",
        type=Path,
        nargs="+",
        required=True,
        help="Source timings.jsonl files or state directories to merge",
    )

    run_parser = report_sub.add_parser("run", help="Record wall time and exit status of a command")
    add_state_argument(run_parser, state_required=False)
    run_parser.add_argument("--phase", required=True)
    run_parser.add_argument("command", nargs=argparse.REMAINDER)

    # 7. update
    update_parser = subparsers.add_parser("update", help="Prepare, apply, or merge verified multi-lane flake lockfile updates")
    add_state_argument(update_parser, state_required=False)
    add_project_arguments(update_parser, include_scope=False)
    update_parser.add_argument("operation", choices=["prepare", "apply", "merge"])
    update_parser.add_argument(
        "--lane",
        default=None,
        help="Update lane name from outputs.lib.ci.update.lanes",
    )
    update_parser.add_argument(
        "--update-locks",
        action="store_true",
        help="Run nix flake update for configured lane targets before preparing candidate",
    )
    update_parser.add_argument(
        "--target-branch",
        default=None,
        help="Override target default branch for update merge",
    )

    return parser


def require_state(parser, args):
    state = getattr(args, "state", None)
    if state is None:
        parser.error("--state is required")
    return Path(state)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.subcommand == "explain":
        explain_project(
            project_dir=args.project_dir,
            override_inputs=args.override_inputs,
            as_json=args.as_json,
        )
        return 0

    if args.subcommand == "verify":
        verify_project(
            project_dir=args.project_dir,
            scope=args.scope,
            state=getattr(args, "state", None),
            override_inputs=args.override_inputs,
            skip_vms=args.skip_vms,
            jobs=args.jobs,
        )
        return 0

    if args.subcommand == "evaluate":
        state = require_state(parser, args)
        evaluate_manifest(
            project_dir=args.project_dir,
            state=state,
            scope=args.scope,
            override_inputs=args.override_inputs,
        )
        return 0

    if args.subcommand == "build":
        state = require_state(parser, args)
        build_group(
            state=state,
            group_name=args.group,
            pass_name=args.pass_name,
            jobs=args.jobs,
            github_actions=args.github_actions,
        )
        return 0

    if args.subcommand == "run-groups":
        state = require_state(parser, args)
        run_all_groups(
            state=state,
            pass_name=args.pass_name,
            publish=args.publish,
            build_tmp=args.build_tmp,
            github_actions=args.github_actions,
            mode=args.mode,
        )
        return 0

    if args.subcommand == "plan-vms":
        state = require_state(parser, args)
        plan_vms(
            state=state,
            pass_name=args.pass_name,
            output_json=args.output_json,
        )
        return 0

    if args.subcommand == "cache":
        if __package__ in (None, ""):
            from cache import run_cache_command
        else:
            from .cache import run_cache_command
        if args.operation == "import-delta":
            if args.src is None:
                parser.error("cache import-delta requires --src")
            run_cache_command(
                operation="import-delta",
                src=args.src,
                state=getattr(args, "state", None),
            )
            return 0
        state = require_state(parser, args)
        if args.operation == "export-delta" and args.dest is None:
            parser.error("cache export-delta requires --dest")
        run_cache_command(
            operation=args.operation,
            state=state,
            phase=args.phase,
            finish=args.finish,
            no_ssl=args.no_ssl,
            publish=args.publish,
            dest=args.dest,
            src=args.src,
            include_groups=args.include_groups,
            include_exports=args.include_exports,
        )
        return 0

    if args.subcommand == "report":
        state = require_state(parser, args)
        if args.operation == "monitor":
            monitor(state, args.container_pid)
            return 0
        if args.operation == "sample":
            resource_sample(state, cgroup_path(args.container_pid))
            return 0
        if args.operation == "verify":
            verify_results(state, args.pass_name)
            return 0
        if args.operation == "summary":
            print(render(state), end="")
            return 0
        if args.operation == "merge-timings":
            merge_timings(state, args.from_files)
            return 0
        if args.operation == "run":
            command = args.command[1:] if args.command[:1] == ["--"] else args.command
            if not command:
                parser.error("report run requires a command after --")
            return run_phase(state, args.phase, command)

    if args.subcommand == "update":
        state = require_state(parser, args)
        if args.operation == "prepare":
            update_prepare(
                project_dir=args.project_dir,
                state=state,
                lane=args.lane,
                update_locks=args.update_locks,
                override_inputs=args.override_inputs,
            )
            return 0
        if args.operation == "apply":
            update_apply(
                project_dir=args.project_dir,
                state=state,
            )
            return 0
        if args.operation == "merge":
            update_merge(
                project_dir=args.project_dir,
                state=state,
                target_branch=args.target_branch,
            )
            return 0

    parser.error(f"Unsupported subcommand: {args.subcommand}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
