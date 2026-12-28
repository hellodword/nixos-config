#!/usr/bin/env python3
"""Unified CLI entrypoint for shared Nix CI workflows (explain / verify / evaluate / build / cache / report / update)."""

import argparse
from pathlib import Path
import sys

sys.dont_write_bytecode = True

# Allow execution both as `python3 -m infra.ci` and `python3 /path/to/infra/ci`.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from build import build_group, plan_vms, prepare_exports, run_all_groups
    from evaluate import evaluate_manifest, explain_project, instantiate_targets, verify_project
    from report import cgroup_path, merge_timings, monitor, render, resource_sample, run_phase, verify_results
    from update import apply_bundle as update_apply, merge as update_merge, prepare as update_prepare
else:
    from .build import build_group, plan_vms, prepare_exports, run_all_groups
    from .evaluate import evaluate_manifest, explain_project, instantiate_targets, verify_project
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


def add_project_arguments(parser, *, include_scope=True, default_project_dir=Path(".")):
    default_help = (
        "Consumer repository directory (default: current directory)"
        if default_project_dir is not None
        else "Consumer repository directory (default: projectDir from manifest.json)"
    )
    parser.add_argument(
        "--project-dir",
        type=Path,
        default=default_project_dir,
        help=default_help,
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
        description="Inspect lib.ci contracts, verify scopes, instantiate and build groups, manage signed caches, render reports, and run multi-lane flake updates.",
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
    eval_parser.add_argument(
        "--upgrade", action="store_true",
        help="Evaluate lib.ci.upgradeScopes for the prepared update candidate in --state",
    )

    # 3b. instantiate
    inst_parser = subparsers.add_parser(
        "instantiate",
        help="Instantiate derivations in /nix/store for a single manifest group or declared exportJobs",
    )
    add_state_argument(inst_parser, state_required=False)
    add_project_arguments(inst_parser, include_scope=False, default_project_dir=None)
    inst_target = inst_parser.add_mutually_exclusive_group(required=True)
    inst_target.add_argument(
        "--group",
        default=None,
        help="Execution group name from manifest.json to instantiate",
    )
    inst_target.add_argument(
        "--exports",
        action="store_true",
        help="Instantiate declared scope exportJobs from manifest.json",
    )

    # 4. build
    bld_parser = subparsers.add_parser("build", help="Build an evaluated execution group")
    add_state_argument(bld_parser, state_required=False)
    bld_parser.add_argument("--group", required=True, help="Execution group name from manifest.json")
    bld_parser.add_argument("--jobs", type=int, help="Override Nix --max-jobs concurrency")
    bld_parser.add_argument("--github-actions", action="store_true", help="Emit ::error:: annotations")

    # 4b. run-groups
    groups_parser = subparsers.add_parser(
        "run-groups",
        help="Execute Stage 1 non-VM manifest groups, link /ci/jobs outputs, verify targets, and drain cache",
    )
    add_state_argument(groups_parser, state_required=False)
    groups_parser.add_argument(
        "--mode",
        choices=["non-vm"],
        default="non-vm",
        help="Execute Stage 1 non-VM groups",
    )
    groups_parser.add_argument("--plan-vms", type=Path, metavar="PATH", help="Plan VM groups and write JSON before draining")
    for command in (groups_parser, bld_parser):
        command.add_argument("--publish", action="store_true", help="Publish signed cache paths during the build")
        command.add_argument("--signing-key-file", type=Path, help="One-time signing key for --publish")
    groups_parser.add_argument("--github-actions", action="store_true", help="Emit ::error:: annotations")

    # 4c. plan-vms
    plan_parser = subparsers.add_parser(
        "plan-vms",
        help="Check VM groups against local store and substituters, record cached groups, and emit uncached matrix",
    )
    add_state_argument(plan_parser, state_required=False)
    plan_parser.add_argument("--output-json", type=Path, default=None, help="Optional file path to write JSON plan")

    # 4d. prepare-exports
    prep_exp_parser = subparsers.add_parser(
        "prepare-exports",
        help="Substitute cached exportJobs directly, build only uncached export targets, and link <state>/jobs/<name>",
    )
    add_state_argument(prep_exp_parser, state_required=False)
    add_project_arguments(prep_exp_parser, include_scope=False, default_project_dir=None)

    # 5. cache
    cache_parser = subparsers.add_parser(
        "cache",
        help="Configure substituters and publish signed OCI cache paths",
    )
    add_state_argument(cache_parser, state_required=False)
    cache_sub = cache_parser.add_subparsers(dest="operation", required=True)
    probe_parser = cache_sub.add_parser("probe-target", help="Probe direct registry connectivity")
    init_parser = cache_sub.add_parser("initialize", help="Verify signing identity and initialize cache targets")
    client_parser = cache_sub.add_parser("configure-client", help="Write Nix client configuration")
    for command in (probe_parser, init_parser, client_parser):
        add_state_argument(command)
    init_parser.add_argument("--signing-key-file", type=Path, required=True, help="One-time signing key")
    init_parser.add_argument("--skip-initialize", action="store_true", help="Only verify the signing identity")
    client_parser.add_argument("--publish", action="store_true", help="Require target substituter availability")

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
        "--bootstrap-override-input",
        dest="bootstrap_override_inputs",
        nargs=2,
        action="append",
        metavar=("INPUT", "REF"),
        default=[],
        help="Bootstrap pre-update lane discovery without exempting post-update metadata validation (repeatable)",
    )
    update_parser.add_argument(
        "--timings", type=Path, help="Read verified candidate warnings from the final timings file",
    )
    update_parser.add_argument(
        "--expected-head",
        default=None,
        help="Expected candidate commit SHA when applying a git bundle",
    )
    update_parser.add_argument(
        "--target-branch",
        default=None,
        help="Target branch to fast-forward when merging a verified candidate",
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
            upgrade=args.upgrade,
        )
        return 0

    if args.subcommand == "instantiate":
        state = require_state(parser, args)
        instantiate_targets(
            state=state,
            project_dir=args.project_dir,
            group_name=args.group,
            exports=args.exports,
            override_inputs=args.override_inputs,
        )
        return 0

    if args.subcommand in ("build", "run-groups") and args.publish and not args.signing_key_file:
        parser.error("--publish requires --signing-key-file")

    if args.subcommand == "build":
        state = require_state(parser, args)
        build_group(
            state=state,
            group_name=args.group,
            publish=args.publish,
            signing_key_file=args.signing_key_file,
            jobs=args.jobs,
            github_actions=args.github_actions,
        )
        return 0

    if args.subcommand == "run-groups":
        state = require_state(parser, args)
        run_all_groups(
            state=state,
            publish=args.publish,
            github_actions=args.github_actions,
            mode=args.mode,
            signing_key_file=args.signing_key_file,
            plan_vms_path=args.plan_vms,
        )
        return 0

    if args.subcommand == "plan-vms":
        state = require_state(parser, args)
        plan_vms(
            state=state,
            output_json=args.output_json,
        )
        return 0

    if args.subcommand == "prepare-exports":
        state = require_state(parser, args)
        prepare_exports(
            state=state,
            project_dir=args.project_dir,
            override_inputs=args.override_inputs,
        )
        return 0

    if args.subcommand == "cache":
        if __package__ in (None, ""):
            from cache import run_cache_command
        else:
            from .cache import run_cache_command
        state = require_state(parser, args)
        run_cache_command(
            operation=args.operation,
            state=state,
            signing_key_file=getattr(args, "signing_key_file", None),
            skip_initialize=getattr(args, "skip_initialize", False),
            publish=getattr(args, "publish", False),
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
            verify_results(state)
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
                bootstrap_override_inputs=args.bootstrap_override_inputs,
            )
            return 0
        if args.operation == "apply":
            update_apply(
                project_dir=args.project_dir,
                state=state,
                expected_head=args.expected_head,
            )
            return 0
        if args.operation == "merge":
            update_merge(
                project_dir=args.project_dir,
                state=state,
                timings=args.timings,
                target_branch=args.target_branch,
            )
            return 0

    parser.error(f"Unsupported subcommand: {args.subcommand}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
