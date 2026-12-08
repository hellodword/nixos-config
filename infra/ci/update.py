#!/usr/bin/env python3
"""Prepare multi-lane flake update candidates and atomically fast-forward verified PRs."""

import copy
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import unquote, urlparse

try:
    from .evaluate import load_ci_metadata
except ImportError:
    from evaluate import load_ci_metadata


def run(command, **kwargs):
    return subprocess.check_output(command, text=True, **kwargs).strip()


def load_lane_policy(project_dir, lane=None, *, override_inputs=None):
    project_dir = Path(project_dir).resolve()
    metadata = load_ci_metadata(project_dir, override_inputs=override_inputs)
    update_meta = metadata.get("update") or {}
    lane_order = list(update_meta.get("laneOrder") or [])
    lanes = update_meta.get("lanes") or {}
    root_lockfile = update_meta.get("rootLockfile") or "flake.lock"

    if not lane_order:
        raise RuntimeError("lib.ci.update defines no automated update lanes")

    if lane is None:
        if len(lane_order) == 1:
            lane_name = lane_order[0]
        else:
            raise RuntimeError(
                "--lane is required when multiple update lanes are configured; "
                f"available lanes: {', '.join(lane_order)}"
            )
    else:
        if lane not in lanes:
            raise RuntimeError(
                f"Unknown update lane '{lane}'; available lanes: {', '.join(lane_order)}"
            )
        lane_name = lane

    return lanes[lane_name], root_lockfile


def needs_candidate(before, after, ignore_only_inputs):
    """Return True when lockfile changes include anything beyond ignored snapshot revisions."""
    if not ignore_only_inputs:
        return after != before
    normalized = copy.deepcopy(after)
    before_root_inputs = before.get("nodes", {}).get(before.get("root"), {}).get("inputs", {})
    after_root_inputs = after.get("nodes", {}).get(after.get("root"), {}).get("inputs", {})
    for name in ignore_only_inputs:
        old_node = before_root_inputs.get(name)
        new_node = after_root_inputs.get(name)
        if not isinstance(old_node, str) or old_node != new_node:
            continue
        old_lock = before["nodes"].get(old_node, {}).get("locked", {})
        new_lock = normalized["nodes"].get(new_node, {}).get("locked", {})
        for field in ("rev", "narHash", "lastModified", "revCount"):
            if field in old_lock:
                new_lock[field] = old_lock[field]
            else:
                new_lock.pop(field, None)
    return normalized != before


def _run_git_bundle(command, *, cwd, action):
    result = subprocess.run(
        command,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"{action} failed (exit {result.returncode}): {detail}")


def write_github_outputs(**values):
    if path := os.environ.get("GITHUB_OUTPUT"):
        with Path(path).open("a", encoding="utf-8") as stream:
            for name, value in values.items():
                stream.write(f"{name}={value}\n")


def run_update_targets(project_dir, policy):
    targets = policy.get("targets") or []
    if not targets:
        raise RuntimeError(f"Update lane '{policy.get('name')}' defines no targets")
    for target in targets:
        rel_flake = target.get("flake") or "."
        inputs = list(target.get("inputs") or [])
        command = ["nix", "flake", "update", "--refresh", *inputs]
        if rel_flake != ".":
            command += ["--flake", rel_flake]
        subprocess.run(command, cwd=project_dir, check=True)


def _dirty_worktree_paths(project_dir):
    changed = run(["git", "diff", "--name-only", "HEAD"], cwd=project_dir).splitlines()
    untracked = run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=project_dir,
    ).splitlines()
    return changed, untracked, sorted(dict.fromkeys([*changed, *untracked]))


def prepare(
    *,
    project_dir,
    state,
    lane=None,
    update_locks=False,
    override_inputs=None,
    bootstrap_override_inputs=None,
):
    project_dir = Path(project_dir).resolve()
    state = Path(state).resolve()
    pre_overrides = [*(override_inputs or ()), *(bootstrap_override_inputs or ())]
    policy, root_lockfile = load_lane_policy(
        project_dir,
        lane,
        override_inputs=pre_overrides,
    )
    lane_name = policy["name"]
    scope_label = policy["scope"]

    if update_locks:
        _, _, pre_dirty = _dirty_worktree_paths(project_dir)
        if pre_dirty:
            raise RuntimeError(
                f"Working tree must be clean before running --update-locks (dirty paths: {pre_dirty})"
            )
        run_update_targets(project_dir, policy)

    allowed = list(policy["allowedLockfiles"])
    ignore_only = list(policy.get("ignoreOnlyInputs") or [])
    commit_title = policy["commitTitle"]
    branch_prefix = policy["branchPrefix"]

    changed, untracked, all_touched = _dirty_worktree_paths(project_dir)

    if not all_touched:
        write_github_outputs(changed="false", lane=lane_name, scope=scope_label)
        print(f"Tracked inputs for lane '{lane_name}' are current.", flush=True)
        return {"changed": False, "lane": lane_name, "scope": scope_label}

    disallowed = [path for path in all_touched if path not in allowed]
    if disallowed:
        raise RuntimeError(
            f"Modified paths outside lane '{lane_name}' allowedLockfiles ({allowed}): {disallowed}"
        )

    substantive = False
    for rel_path in changed:
        before_raw = run(["git", "show", f"HEAD:{rel_path}"], cwd=project_dir)
        before = json.loads(before_raw)
        after = json.loads((project_dir / rel_path).read_text(encoding="utf-8"))
        if needs_candidate(before, after, ignore_only if rel_path == root_lockfile else []):
            substantive = True
    if untracked:
        substantive = True

    if not substantive:
        if update_locks and changed:
            subprocess.run(["git", "checkout", "HEAD", "--", *changed], cwd=project_dir, check=True)
        write_github_outputs(changed="false", lane=lane_name, scope=scope_label)
        print(
            f"Only ignored snapshot revisions changed in lane '{lane_name}'; skipping candidate creation.",
            flush=True,
        )
        return {"changed": False, "lane": lane_name, "scope": scope_label}

    if update_locks:
        try:
            load_ci_metadata(project_dir, override_inputs=override_inputs)
        except RuntimeError as error:
            if changed:
                subprocess.run(["git", "checkout", "HEAD", "--", *changed], cwd=project_dir, check=True)
            for rel_path in untracked:
                (project_dir / rel_path).unlink(missing_ok=True)
            raise RuntimeError(
                f"Updated lockfiles for lane '{lane_name}' cannot evaluate outputs.lib.ci.metadata "
                "without bootstrap overrides; advance the CI infrastructure input lane first."
            ) from error

    state.mkdir(parents=True, exist_ok=True)
    base = run(["git", "rev-parse", "HEAD"], cwd=project_dir)
    subprocess.run(["git", "add", "--", *all_touched], cwd=project_dir, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=github-actions[bot]",
            "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--no-gpg-sign",
            "-m",
            commit_title,
        ],
        cwd=project_dir,
        check=True,
    )
    head = run(["git", "rev-parse", "HEAD"], cwd=project_dir)
    run_id = os.environ.get("GITHUB_RUN_ID", "local")
    run_attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    branch = f"{branch_prefix}-{run_id}-{run_attempt}"
    record = {
        "base": base,
        "head": head,
        "branch": branch,
        "lane": lane_name,
        "scope": scope_label,
        "commitTitle": commit_title,
        "lockfiles": all_touched,
    }
    (state / "update.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    bundle_path = state / "candidate.bundle"
    bundle_path.unlink(missing_ok=True)
    _run_git_bundle(
        ["git", "bundle", "create", str(bundle_path), f"{base}..HEAD"],
        cwd=project_dir,
        action="git bundle create",
    )
    write_github_outputs(changed="true", sha=head, lane=lane_name, scope=scope_label)
    print(
        f"Prepared update candidate {head} for lane '{lane_name}' (scope '{scope_label}') from base {base}.",
        flush=True,
    )
    return {"changed": True, **record}


def apply_bundle(*, project_dir, state, expected_head=None):
    project_dir = Path(project_dir).resolve()
    state = Path(state).resolve()
    update_file = state / "update.json"
    bundle_file = state / "candidate.bundle"
    if not update_file.exists():
        raise RuntimeError(f"Update record not found: {update_file}")
    if not bundle_file.exists():
        raise RuntimeError(f"Candidate git bundle not found: {bundle_file}")

    _, _, dirty = _dirty_worktree_paths(project_dir)
    if dirty:
        raise RuntimeError(
            f"Working tree must be clean before applying candidate bundle (dirty paths: {dirty})"
        )

    record = json.loads(update_file.read_text(encoding="utf-8"))
    head = record["head"]
    base = record["base"]
    if expected_head and head != expected_head:
        raise RuntimeError(f"Candidate head mismatch: update.json={head} expected={expected_head}")
    lane_name = record.get("lane", "")
    scope_label = record.get("scope", "")

    _run_git_bundle(
        ["git", "bundle", "verify", str(bundle_file)],
        cwd=project_dir,
        action="git bundle verify",
    )
    subprocess.run(
        ["git", "fetch", "--quiet", str(bundle_file), "HEAD"],
        cwd=project_dir,
        check=True,
    )
    fetched = run(["git", "rev-parse", "FETCH_HEAD"], cwd=project_dir)
    if fetched != head:
        raise RuntimeError(
            f"Candidate bundle FETCH_HEAD ({fetched}) does not match update.json head ({head})"
        )
    subprocess.run(
        ["git", "checkout", "--quiet", "--detach", head],
        cwd=project_dir,
        check=True,
    )
    parent = run(["git", "rev-parse", "HEAD^"], cwd=project_dir)
    if parent != base:
        raise RuntimeError(
            f"Restored candidate parent ({parent}) does not match update.json base ({base})"
        )

    write_github_outputs(sha=head, lane=lane_name, scope=scope_label)
    print(f"Applied candidate bundle at verified commit {head} (base {base}).", flush=True)
    return record


def _get_remote_url(project_dir, remote_name="origin"):
    try:
        return run(["git", "remote", "get-url", remote_name], cwd=project_dir)
    except subprocess.CalledProcessError:
        return None


def is_local_git_remote(project_dir, remote_name="origin"):
    remote_url = _get_remote_url(project_dir, remote_name)
    if not remote_url:
        return False
    parsed = urlparse(remote_url)
    return parsed.scheme in ("", "file")


def _resolve_local_origin_head(project_dir, remote_name="origin"):
    try:
        origin_ref = run(
            ["git", "symbolic-ref", "--quiet", "--short", f"refs/remotes/{remote_name}/HEAD"],
            cwd=project_dir,
        )
        prefix = f"{remote_name}/"
        if origin_ref.startswith(prefix) and origin_ref[len(prefix) :]:
            return origin_ref[len(prefix) :]
    except subprocess.CalledProcessError:
        pass

    remote_url = _get_remote_url(project_dir, remote_name)
    if remote_url:
        parsed = urlparse(remote_url)
        if parsed.scheme in ("", "file"):
            raw_path = unquote(parsed.path) if parsed.scheme == "file" else remote_url
            origin_path = (Path(project_dir) / raw_path).resolve()
            if origin_path.exists():
                try:
                    bare_head = run(
                        ["git", f"--git-dir={origin_path}", "symbolic-ref", "--quiet", "--short", "HEAD"],
                        cwd=project_dir,
                    )
                    if bare_head:
                        exists = subprocess.run(
                            [
                                "git",
                                f"--git-dir={origin_path}",
                                "show-ref",
                                "--verify",
                                "--quiet",
                                f"refs/heads/{bare_head}",
                            ],
                            cwd=project_dir,
                        )
                        if exists.returncode == 0:
                            return bare_head
                except subprocess.CalledProcessError:
                    pass

    try:
        current_branch = run(["git", "branch", "--show-current"], cwd=project_dir)
        if current_branch:
            return current_branch
    except subprocess.CalledProcessError:
        pass
    return None


def resolve_target_branch(project_dir, repository=None):
    if env_branch := os.environ.get("NIX_CI_DEFAULT_BRANCH", "").strip():
        return env_branch
    repo_slug = (repository or os.environ.get("GITHUB_REPOSITORY") or "").strip()
    local_remote = is_local_git_remote(project_dir, "origin")
    if repo_slug and not local_remote:
        queried = run(
            ["gh", "api", f"repos/{repo_slug}", "--jq", ".default_branch"],
            cwd=project_dir,
        )
        if queried:
            return queried
    if local_head := _resolve_local_origin_head(project_dir, "origin"):
        return local_head
    if ref_name := os.environ.get("GITHUB_REF_NAME", "").strip():
        return ref_name
    return "master"


def _report_stale_target_branch(*, target_branch, lane_label, base, head, current):
    message = (
        f"Target branch '{target_branch}' advanced from {base} to {current} while "
        f"{lane_label} candidate {head} was verifying; failing stale merge."
    )
    print(message, flush=True)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write(
                f"### Stale update candidate rejected (`{lane_label}`)\n\n"
                f"Remote target branch `{target_branch}` advanced from `{base}` to `{current}` "
                f"while candidate `{head}` was verifying. Re-run the `{lane_label}` update lane "
                f"from `{current}`.\n\n"
            )
    write_github_outputs(
        merged="false",
        sha=head,
        remote_head=current,
        target_branch=target_branch,
    )
    raise RuntimeError(message)


def merge(*, project_dir, state):
    project_dir = Path(project_dir).resolve()
    state = Path(state).resolve()
    record = json.loads((state / "update.json").read_text(encoding="utf-8"))
    repository = os.environ["GITHUB_REPOSITORY"]
    target = resolve_target_branch(project_dir, repository)
    head = record["head"]
    base = record["base"]
    branch = record["branch"]
    lane_label = record["lane"]
    commit_title = record.get("commitTitle", f"chore: update {lane_label} flake inputs")
    lockfiles = ", ".join(f"`{path}`" for path in record.get("lockfiles", ["flake.lock"]))

    if run(["git", "rev-parse", "HEAD"], cwd=project_dir) != head or run(
        ["git", "status", "--porcelain"], cwd=project_dir
    ):
        raise RuntimeError("The verified candidate working tree must remain clean and at record['head']")

    current = run(
        ["gh", "api", f"repos/{repository}/git/ref/heads/{target}", "--jq", ".object.sha"],
        cwd=project_dir,
    )
    if current not in (base, head):
        _report_stale_target_branch(
            target_branch=target,
            lane_label=lane_label,
            base=base,
            head=head,
            current=current,
        )

    pr = run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            repository,
            "--head",
            branch,
            "--state",
            "all",
            "--json",
            "url",
            "--jq",
            ".[0].url // empty",
        ],
        cwd=project_dir,
    )
    if current == base:
        push_cmd = ["git"]
        if not is_local_git_remote(project_dir, "origin"):
            push_cmd += [
                "-c",
                "credential.helper=",
                "-c",
                "credential.helper=!gh auth git-credential",
            ]
        push_cmd += ["push", "origin", f"{head}:refs/heads/{branch}"]
        subprocess.run(push_cmd, cwd=project_dir, check=True)

        if not pr:
            body = state / "pull-request.md"
            server_url = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
            run_id = os.environ.get("GITHUB_RUN_ID", "0")
            run_url = f"{server_url}/{repository}/actions/runs/{run_id}"
            body.write_text(
                f"Update locked inputs in {lockfiles} (lane `{lane_label}`).\n\n"
                f"Validation passed at `{head}` from base `{base}`. [Validation run]({run_url}).\n",
                encoding="utf-8",
            )
            pr = run(
                [
                    "gh",
                    "pr",
                    "create",
                    "--repo",
                    repository,
                    "--base",
                    target,
                    "--head",
                    branch,
                    "--title",
                    commit_title,
                    "--body-file",
                    str(body),
                ],
                cwd=project_dir,
            )
        try:
            run(
                [
                    "gh",
                    "api",
                    "--method",
                    "PATCH",
                    f"repos/{repository}/git/refs/heads/{target}",
                    "-f",
                    f"sha={head}",
                    "-F",
                    "force=false",
                ],
                cwd=project_dir,
            )
        except subprocess.CalledProcessError:
            current = run(
                ["gh", "api", f"repos/{repository}/git/ref/heads/{target}", "--jq", ".object.sha"],
                cwd=project_dir,
            )
            if current != head:
                subprocess.run(
                    ["gh", "pr", "close", pr, "--repo", repository, "--delete-branch"],
                    cwd=project_dir,
                    check=True,
                )
                if current != base:
                    _report_stale_target_branch(
                        target_branch=target,
                        lane_label=lane_label,
                        base=base,
                        head=head,
                        current=current,
                    )
                raise

    if pr:
        deadline = time.monotonic() + 60
        while True:
            status = run(
                ["gh", "pr", "view", pr, "--repo", repository, "--json", "state", "--jq", ".state"],
                cwd=project_dir,
            )
            if status == "MERGED":
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"Target branch '{target}' advanced to {head}, "
                    f"but GitHub has not confirmed {pr} as merged; branch retained"
                )
            time.sleep(2)

    subprocess.run(
        ["gh", "api", "--method", "DELETE", f"repos/{repository}/git/refs/heads/{branch}"],
        cwd=project_dir,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    print(f"Merged {pr} into '{target}' at verified revision {head}.", flush=True)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write(
                f"Verified `{lane_label}` update: {pr}\n\n"
                f"Merged revision into `{target}`: `{head}`.\n\n"
            )
    write_github_outputs(merged="true", sha=head, pr=pr, target_branch=target)
    return {"merged": True, "head": head, "pr": pr, "targetBranch": target}
