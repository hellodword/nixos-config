#!/usr/bin/env python3
"""Prepare multi-lane flake update candidates and atomically fast-forward verified PRs."""

import base64
from contextlib import contextmanager, nullcontext
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from urllib.parse import unquote, urlparse

try:
    from .evaluate import load_ci_metadata
    from .report import latest_verification, read_records, warning_section
except ImportError:
    from evaluate import load_ci_metadata
    from report import latest_verification, read_records, warning_section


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


def _same_subtree(old_lock, new_lock, directory, flake_dir):
    """Only matching, reachable Git trees can suppress a revision update."""
    revisions = [lock.get("rev") for lock in (old_lock, new_lock)]
    if not all(isinstance(rev, str) and re.fullmatch(r"[0-9a-f]{40}", rev) for rev in revisions):
        return False
    if not isinstance(directory, str) or Path(directory).is_absolute() or ".." in Path(directory).parts:
        return False

    def tree(repo, rev):
        return run(
            ["git", "rev-parse", "--verify", f"{rev}:{directory.rstrip('/')}/"],
            cwd=repo, stderr=subprocess.DEVNULL, timeout=30,
        )

    try:
        if new_lock["type"] == "github":
            owner, repo = new_lock["owner"], new_lock["repo"]
            if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in (owner, repo)):
                return False
            with tempfile.TemporaryDirectory() as bare:
                run(["git", "init", "--quiet", "--bare"], cwd=bare)
                env = os.environ | {"GIT_TERMINAL_PROMPT": "0"}
                git = ["git"]
                if token := os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"):
                    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
                    env["GITHUB_AUTH_HEADER"] = f"Authorization: Basic {auth}"
                    git.append("--config-env=http.https://github.com/.extraheader=GITHUB_AUTH_HEADER")
                run(
                    [*git, "fetch", "--quiet", "--filter=blob:none", "--no-tags", "--depth=1",
                     f"https://github.com/{owner}/{repo}.git", *revisions],
                    cwd=bare, env=env, stderr=subprocess.DEVNULL, timeout=90,
                )
                return tree(bare, revisions[0]) == tree(bare, revisions[1])
        if new_lock["type"] not in ("git", "path"):
            return False
        url = urlparse(new_lock.get("url") or new_lock.get("path", ""))
        if not url.path or url.scheme not in ("", "file", "git+file") or url.netloc:
            return False
        local = Path(flake_dir) / unquote(url.path)
        return tree(local, revisions[0]) == tree(local, revisions[1])
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        return False


def needs_candidate(before, after, ignore_only_inputs, *, flake_dir="."):
    """Compare the lock graph while ignoring snapshot metadata for unchanged inputs."""
    normalized = copy.deepcopy(after)
    before_root_inputs = before.get("nodes", {}).get(before.get("root"), {}).get("inputs", {})
    after_root_inputs = after.get("nodes", {}).get(after.get("root"), {}).get("inputs", {})
    ignored = {
        key for name in ignore_only_inputs
        if isinstance(key := before_root_inputs.get(name), str) and key == after_root_inputs.get(name)
    }

    def source(lock):
        return {k: v for k, v in lock.items() if k not in {"rev", "narHash", "lastModified", "revCount"}}

    for key, node in normalized.get("nodes", {}).items():
        old_lock = before.get("nodes", {}).get(key, {}).get("locked")
        new_lock = node.get("locked")
        if not old_lock or not new_lock or old_lock == new_lock:
            continue
        if source(old_lock) != source(new_lock):
            continue
        directory = new_lock.get("dir") or node.get("original", {}).get("dir")
        if key not in ignored and not (directory and _same_subtree(old_lock, new_lock, directory, flake_dir)):
            continue
        node["locked"] = old_lock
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


@contextmanager
def _lock_transaction(project_dir, policy):
    _, _, dirty = _dirty_worktree_paths(project_dir)
    if dirty:
        raise RuntimeError(
            f"Working tree must be clean before running --update-locks (dirty paths: {dirty})"
        )
    allowed = policy["allowedLockfiles"]
    if not allowed:
        raise RuntimeError(f"Update lane '{policy['name']}' defines no lockfiles")
    tracked = run(["git", "--literal-pathspecs", "ls-files", "--", *allowed], cwd=project_dir).splitlines()
    new = set(allowed) - set(tracked)
    for path in new:
        lock = project_dir / path
        if not lock.resolve().is_relative_to(project_dir) or lock.exists() or lock.is_symlink():
            raise RuntimeError(f"Cannot create lockfile: {path}")

    try:
        run_update_targets(project_dir, policy)
        yield new
    except BaseException:
        if tracked:
            run(["git", "checkout", "HEAD", "--", *tracked], cwd=project_dir)
        if new:
            run(["git", "--literal-pathspecs", "reset", "--quiet", "HEAD", "--", *sorted(new)], cwd=project_dir)
            for path in new:
                (project_dir / path).unlink(missing_ok=True)
        raise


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
    allowed = list(policy["allowedLockfiles"])
    ignore_only = list(policy.get("ignoreOnlyInputs") or [])
    commit_title = policy["commitTitle"]
    branch_prefix = policy["branchPrefix"]

    transaction = _lock_transaction(project_dir, policy) if update_locks else nullcontext(set())
    with transaction as new:
        changed, untracked, all_touched = _dirty_worktree_paths(project_dir)
        disallowed = [path for path in all_touched if path not in allowed]
        if disallowed:
            raise RuntimeError(
                f"Modified paths outside lane '{lane_name}' allowedLockfiles ({allowed}): {disallowed}"
            )

        substantive = False
        for rel_path in all_touched:
            path = project_dir / rel_path
            after = json.loads(path.read_text(encoding="utf-8"))
            if rel_path in new or rel_path in untracked:
                substantive = True
                continue
            before = json.loads(run(["git", "show", f"HEAD:{rel_path}"], cwd=project_dir))
            if needs_candidate(
                before, after, ignore_only if rel_path == root_lockfile else [], flake_dir=path.parent,
            ):
                substantive = True

        if not substantive:
            if update_locks and changed:
                subprocess.run(["git", "checkout", "HEAD", "--", *changed], cwd=project_dir, check=True)
            write_github_outputs(changed="false", lane=lane_name, scope=scope_label)
            print(f"No substantive input changes in lane '{lane_name}'.", flush=True)
            return {"changed": False, "lane": lane_name, "scope": scope_label}

        if update_locks:
            try:
                load_ci_metadata(project_dir, override_inputs=override_inputs)
            except RuntimeError as error:
                if not bootstrap_override_inputs:
                    raise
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


def _origin_git(project_dir):
    if is_local_git_remote(project_dir):
        return ["git"]
    return ["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]


def _contains_candidate(project_dir, target, head, current):
    # The checkout predates verification. Fetch the history containing the API's observed SHA.
    subprocess.run(
        [*_origin_git(project_dir), "fetch", "--no-tags", "origin",
         f"+refs/heads/{target}:refs/remotes/origin/{target}"],
        cwd=project_dir, check=True,
    )
    result = subprocess.run(["git", "merge-base", "--is-ancestor", head, current], cwd=project_dir)
    if result.returncode == 1:
        return False
    result.check_returncode()
    return True


def _candidate_pulls(project_dir, repository, target, branch):
    pulls = json.loads(run(
        ["gh", "pr", "list", "--repo", repository, "--base", target, "--head", branch,
         "--state", "all", "--json", "url,state,headRefOid,mergeCommit,isCrossRepository"],
        cwd=project_dir,
    ))
    return [item for item in pulls if not item.get("isCrossRepository")]


def _fast_forward(project_dir, repository, target, record, pr):
    head, base = record["head"], record["base"]
    try:
        run(
            ["gh", "api", "--method", "PATCH", f"repos/{repository}/git/refs/heads/{target}",
             "-f", f"sha={head}", "-F", "force=false"],
            cwd=project_dir,
        )
    except subprocess.CalledProcessError:
        current = run(
            ["gh", "api", f"repos/{repository}/git/ref/heads/{target}", "--jq", ".object.sha"],
            cwd=project_dir,
        )
        if current == head:
            return head
        if current != base and _contains_candidate(project_dir, target, head, current):
            return current
        run(["gh", "pr", "close", pr, "--repo", repository], cwd=project_dir)
        if current != base:
            _report_stale_target_branch(
                target_branch=target, lane_label=record["lane"], base=base, head=head, current=current,
            )
        raise
    return head


def _wait_for_merge(project_dir, repository, pr):
    deadline = time.monotonic() + 60
    while True:
        status = run(
            ["gh", "pr", "view", pr, "--repo", repository, "--json", "state", "--jq", ".state"],
            cwd=project_dir,
        )
        if status == "MERGED":
            return
        if status == "CLOSED" or time.monotonic() >= deadline:
            raise RuntimeError(f"GitHub has not confirmed {pr} as merged (state {status})")
        time.sleep(2)


def _confirm_existing_merge(project_dir, repository, pulls, head, current):
    merged = next((
        item["url"] for item in pulls if item["state"] == "MERGED"
        and head in (item.get("headRefOid"), (item.get("mergeCommit") or {}).get("oid"))
    ), None)
    duplicates = [
        item["url"] for item in pulls if item["state"] == "OPEN" and item["headRefOid"] == head
    ]
    if current == head and not merged:
        if not duplicates:
            raise RuntimeError(f"No pull request confirms the verified candidate {head}")
        _wait_for_merge(project_dir, repository, duplicates[0])
        return duplicates[0]
    # A later fast-forward can leave a duplicate PR open even though the target contains head.
    for duplicate in duplicates:
        run(["gh", "pr", "close", duplicate, "--repo", repository], cwd=project_dir)
    return merged or next(iter(duplicates), "")


def merge(*, project_dir, state, timings=None):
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
    if current not in (base, head) and not _contains_candidate(project_dir, target, head, current):
        _report_stale_target_branch(
            target_branch=target,
            lane_label=lane_label,
            base=base,
            head=head,
            current=current,
        )

    if branch == target:
        raise RuntimeError("Candidate branch must differ from the target branch")
    warnings = {}
    if timings is not None:
        verification = latest_verification(read_records(timings, complete=True))
        if (
            verification.get("candidate") != head or verification.get("pass") != "candidate"
            or not verification.get("complete") or verification.get("incomplete")
        ):
            raise RuntimeError(f"Missing complete upgrade verification for {head}")
        warnings = verification["warnings"]

    body = state / "pull-request.md"
    server_url = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    run_id = os.environ.get("GITHUB_RUN_ID", "0")
    run_url = f"{server_url}/{repository}/actions/runs/{run_id}"
    body.write_text(
        f"Update locked inputs in {lockfiles} (lane `{lane_label}`).\n\n"
        f"Validation passed at `{head}` from base `{base}`. [Validation run]({run_url}).\n"
        + warning_section(warnings),
        encoding="utf-8",
    )

    pulls = _candidate_pulls(project_dir, repository, target, branch)
    pushed = current == base
    if pushed:
        subprocess.run(
            [*_origin_git(project_dir), "push", "origin", f"{head}:refs/heads/{branch}"],
            cwd=project_dir, check=True,
        )
    try:
        if pushed:
            pr = next((item["url"] for item in pulls if item["state"] == "OPEN"), None)
            if pr:
                run(["gh", "pr", "edit", pr, "--repo", repository, "--body-file", str(body)], cwd=project_dir)
            else:
                pr = run(
                    ["gh", "pr", "create", "--repo", repository, "--base", target, "--head", branch,
                     "--title", commit_title, "--body-file", str(body)],
                    cwd=project_dir,
                )
            current = _fast_forward(project_dir, repository, target, record, pr)
            if current != head:
                pulls = _candidate_pulls(project_dir, repository, target, branch)
        if pushed and current == head:
            _wait_for_merge(project_dir, repository, pr)
        else:
            pr = _confirm_existing_merge(project_dir, repository, pulls, head, current)
    finally:
        # A retry may find the temporary branch already removed or reused by another candidate.
        ref = f"refs/heads/{branch}"
        if pushed or run(
            [*_origin_git(project_dir), "ls-remote", "--refs", "origin", ref], cwd=project_dir,
        ) == f"{head}\t{ref}":
            deleted = subprocess.run(
                ["gh", "api", "--method", "DELETE", f"repos/{repository}/git/refs/heads/{branch}"],
                cwd=project_dir, stdout=subprocess.DEVNULL, check=False,
            )
            if deleted.returncode:
                print(f"::warning::Could not confirm deletion of branch {branch}", flush=True)
    print(f"Verified revision {head} is merged into '{target}'.", flush=True)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write(
                f"Verified `{lane_label}` update{f' via {pr}' if pr else ''}.\n\n"
                f"Target `{target}` contains revision `{head}`.\n\n"
            )
    write_github_outputs(merged="true", sha=head, pr=pr, target_branch=target)
    return {"merged": True, "head": head, "pr": pr, "targetBranch": target}
