"""Exercise outputs.lib.ci compile-time input classification, explain/verify diagnostics, multi-lane updates, and distributed bundle/merge handoff."""

import copy
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from tests.integration import finish_precheck, precheck
from tests.support import ROOT

sys.path.insert(0, str(ROOT / "infra/ci"))
import evaluate as eval_mod
import report
import update as update_mod

NIX_CI = [sys.executable, "-B", str(ROOT / "infra/ci")]
INFRA_CI_NIX = str(ROOT / "infra/nix/ci.nix")
checks = precheck("updates")


def eval_nix_expr(expr, *, cwd=ROOT):
    return subprocess.run(
        ["nix", "eval", "--impure", "--json", "--expr", expr],
        cwd=cwd,
        capture_output=True,
        text=True,
    )


def git(directory, *arguments):
    return subprocess.check_output(["git", *arguments], cwd=directory, text=True).strip()


def git_commit(directory, message):
    git(
        directory,
        "-c",
        "user.name=Update fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--no-gpg-sign",
        "--quiet",
        "-m",
        message,
    )


def init_git_repo(directory, *, branch="main", bare=False):
    directory.mkdir(parents=True, exist_ok=True)
    args = ["init", "--quiet", f"--initial-branch={branch}"]
    if bare:
        args.insert(1, "--bare")
    git(directory, *args)
    return directory


def synthetic_group_events(phase, attempt, name, drv, *, vm=False, seconds=1.5):
    out = drv.removesuffix(".drv")
    return [
        {
            "pass": "candidate",
            "phase": phase,
            "attempt": attempt,
            "kind": "build-start",
            "started": "2026-12-07T00:00:00+00:00",
            "log": f"logs/candidate/{phase}/{attempt}.log",
        },
        {
            "pass": "candidate",
            "phase": phase,
            "attempt": attempt,
            "kind": "target",
            "name": name,
            "drv": drv,
            "outputs": [out],
            "vm": vm,
            "source": "executed",
            "success": True,
            "buildSeconds": seconds,
            "restoreSeconds": None,
        },
        {
            "pass": "candidate",
            "phase": phase,
            "attempt": attempt,
            "kind": "build",
            "started": "2026-12-07T00:00:00+00:00",
            "seconds": seconds,
            "returncode": 0,
            "command": ["nix", "build"],
            "log": f"logs/candidate/{phase}/{attempt}.log",
        },
    ]


def upgrade_timings(state, candidate):
    head = candidate["head"]
    warnings = {"lint": ["Format warning"], "vm": ["VM warning"]}
    manifest = {
        "scope": candidate["scope"], "groups": [], "roots": [],
        "upgrade": {"head": head, "lane": candidate["lane"], "warnings": warnings, "prechecks": {}},
    }
    report.record(state, {"kind": "phase", "phase": "evaluate", "returncode": 0, "seconds": 0, "prechecks": {}})
    for job, messages in warnings.items():
        vm = job == "vm"
        phase = "vm-fixture" if vm else "build"
        drv = f"/nix/store/{'1' if vm else '2'}{'0' * 31}-{job}.drv"
        events = synthetic_group_events(phase, f"attempt-{job}", job, drv, vm=vm)
        entry = {key: events[1][key] for key in ("drv", "outputs", "name", "vm")}
        manifest["groups"].append({"name": phase, "vm": "nixos" if vm else None, "entries": [entry]})
        manifest["roots"].append(drv)
        report.record(state, {
            "attr": job, "drvPath": drv, "outputs": {"out": entry["outputs"][0]}, "extraValue": {"warnings": messages},
        }, "evaluation.jsonl")
        filename = f"timings-{phase}.jsonl" if vm else "timings.jsonl"
        if vm:
            report.record(state, {
                "kind": "vm-plan", "pass": "candidate", "candidate": head,
                "cachedGroups": [], "uncachedGroups": [phase],
            })
            report.record(state, {"kind": "phase", "phase": f"instantiate-{phase}", "returncode": 0, "seconds": 0}, filename)
        events[1]["upgradeResult"] = {
            "job": job, "mode": "upgrade", "version": 1, "required": "passed", "warnings": messages,
        }
        for event in events:
            report.record(state, event | {"candidate": head, "stage": "vm" if vm else "build"}, filename)
    (state / "manifest.json").write_text(json.dumps(manifest))


class UpdateContractAndCandidates(unittest.TestCase):
    def test_reusable_workflow_bootstrap(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            origin = init_git_repo(work / "hellodword/nixos-config.git")
            scripts = origin / "infra/ci"
            scripts.mkdir(parents=True)
            for script in ("runner.sh", "bootstrap.sh"):
                shutil.copy(ROOT / "infra/ci" / script, scripts)
            git(origin, "add", "--", "infra/ci/runner.sh", "infra/ci/bootstrap.sh")
            git_commit(origin, "locked runner")
            locked = git(origin, "rev-parse", "HEAD")
            (origin / "infra/version").write_text("default branch")
            git(origin, "add", "--", "infra/version")
            git_commit(origin, "new runner")
            current = git(origin, "rev-parse", "HEAD")
            caller = work / "external"
            caller.mkdir()
            lock = {"root": "project", "nodes": {
                "project": {"inputs": {"core": "pinned", "follow": ["core"]}},
                "pinned": {"locked": {"owner": "hellodword", "repo": "nixos-config", "dir": "infra", "rev": locked}},
            }}
            (caller / "flake.lock").write_text(json.dumps(lock))
            for mode in ("verify", "update"):
                workflow = (ROOT / f".github/workflows/reusable-{mode}.yml").read_text()
                step = workflow.split("id: infra\n", 1)[1].split("run: |\n", 1)[1].split("\n\n", 1)[0]
                temp = work / mode
                temp.mkdir()
                env = os.environ | {
                    "GITHUB_SERVER_URL": work.as_uri(), "RUNNER_TEMP": str(temp),
                    "GITHUB_ENV": str(temp / "env"), "GITHUB_OUTPUT": str(temp / "output"),
                }
                for workspace in (origin, caller):
                    subprocess.run(
                        ["bash", "-euo", "pipefail", "-c", textwrap.dedent(step)], check=True,
                        env=env | {"GITHUB_WORKSPACE": str(workspace)}, capture_output=True,
                    )
                    repo = origin if workspace == origin else temp / "nix-ci-infra"
                    self.assertIn(f"runner={repo}/infra/ci/runner.sh", (temp / "output").read_text().splitlines())
                    self.assertIn(f"NIX_CI_INFRA_DIR={repo}/infra", (temp / "env").read_text().splitlines())
                    self.assertEqual(git(repo, "rev-parse", "HEAD"), current if workspace == origin else locked)
                for revision, expected in ((current, current), (locked, locked), ("0" * 40, current)):
                    lock["nodes"]["pinned"]["locked"]["rev"] = revision
                    (caller / "flake.lock").write_text(json.dumps(lock))
                    subprocess.run(
                        ["bash", str(repo / "infra/ci/runner.sh"), "sync-infra"], check=True,
                        env=env | {"GITHUB_WORKSPACE": str(caller)}, capture_output=True,
                    )
                    self.assertEqual(git(repo, "rev-parse", "HEAD"), expected)
                    self.assertEqual((temp / "env").read_text().splitlines()[-1], f"NIX_CI_INFRA_SHA={expected}")
                lock["nodes"]["pinned"]["locked"]["rev"] = locked
                (caller / "flake.lock").write_text(json.dumps(lock))

    def test_mkproject_compile_time_input_classification_invariants(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            root_lock = work / "flake.lock"
            infra_lock = work / "infra-flake.lock"

            root_lock.write_text(
                json.dumps({
                    "version": 7,
                    "root": "root",
                    "nodes": {
                        "root": {
                            "inputs": {
                                "infra": "infra",
                                "nixpkgs": ["infra", "nixpkgs"],
                                "nixpkgs-remote": "nixpkgs-remote",
                                "addon": "addon",
                                "disko": "disko",
                            }
                        },
                        "infra": {
                            "locked": {"type": "path", "path": "./infra"},
                            "inputs": {"nixpkgs": "nixpkgs_2", "oranc": "oranc"},
                        },
                        "nixpkgs_2": {"locked": {"rev": "a" * 40, "narHash": "hash-a"}},
                        "oranc": {"locked": {"rev": "b" * 40, "narHash": "hash-b"}},
                        "nixpkgs-remote": {"locked": {"type": "github", "owner": "NixOS", "repo": "nixpkgs"}},
                        "addon": {"locked": {"type": "github", "owner": "example", "repo": "addon"}},
                        "disko": {"locked": {"type": "github", "owner": "nix-community", "repo": "disko"}},
                    },
                }),
                encoding="utf-8",
            )
            infra_lock.write_text(
                json.dumps({
                    "version": 7,
                    "root": "root",
                    "nodes": {
                        "root": {"inputs": {"nixpkgs": "nixpkgs", "oranc": "oranc"}},
                        "nixpkgs": {"locked": {"rev": "a" * 40, "narHash": "hash-a"}},
                        "oranc": {"locked": {"rev": "b" * 40, "narHash": "hash-b"}},
                    },
                }),
                encoding="utf-8",
            )

            def mk_expr(
                lanes_nix,
                *,
                manual_nix='[ "disko" ]',
                sub_manual_nix='subflakeManualInputs."./infra" = [ "oranc" ];',
                extra_root_input="",
                default_scope_nix='"default"',
                scope_body_nix='build = builtins.throw "scopes.default.build must stay lazy during metadata evaluation";',
            ):
                return f"""
                let
                  ciLib = import {json.dumps(INFRA_CI_NIX)} {{}};
                  project = ciLib.mkProject {{
                    flake = {json.dumps(str(work))};
                    inputs = {{
                      self = {{}};
                      infra = {{}};
                      nixpkgs = {{}};
                      nixpkgs-remote = {{}};
                      addon = {{}};
                      disko = {{}};
                      {extra_root_input}
                    }};
                    lockFile = {json.dumps(str(root_lock))};
                    subflakes."./infra" = {{
                      inputs = {{ nixpkgs = {{}}; oranc = {{}}; }};
                      lockFile = {json.dumps(str(infra_lock))};
                      lockfileRel = "infra/flake.lock";
                    }};
                    defaultScope = {default_scope_nix};
                    scopes.default = {{ {scope_body_nix} }};
                    update = {{
                      lanes = {lanes_nix};
                      manualInputs = {manual_nix};
                      {sub_manual_nix}
                    }};
                  }};
                in project.metadata
                """

            all_lane = (
                '[ { name = "all"; subflakeInputs."./infra" = [ "nixpkgs" ]; '
                'inputs = [ "nixpkgs-remote" "infra" "addon" ]; commitTitle = "chore: update"; } ]'
            )

            valid_res = eval_nix_expr(
                mk_expr(
                    """[
                      { name = "remote"; inputs = [ "nixpkgs-remote" ]; commitTitle = "chore: update remote"; }
                      { name = "base"; subflakeInputs."./infra" = [ "nixpkgs" ]; inputs = [ "infra" "addon" ]; commitTitle = "chore: update base"; }
                    ]"""
                )
            )
            self.assertEqual(valid_res.returncode, 0, valid_res.stderr)
            original = infra_lock.read_text()
            for name, field in [("nixpkgs", "rev"), ("oranc", "narHash")]:
                drift = json.loads(original)
                drift["nodes"][name]["locked"][field] = "c" * 40
                infra_lock.write_text(json.dumps(drift))
                rejected = eval_nix_expr(mk_expr(all_lane))
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn(f"shared input '{name}' differs", rejected.stderr)
            infra_lock.write_text(original)
            valid_meta = json.loads(valid_res.stdout)
            self.assertFalse(valid_meta["scopes"]["default"]["driverKvm"])
            self.assertEqual(valid_meta["update"]["laneOrder"], ["remote", "base"])
            self.assertEqual(
                valid_meta["update"]["followedInputs"],
                [{"name": "nixpkgs", "follows": "infra/nixpkgs"}],
            )
            self.assertEqual(
                valid_meta["update"]["lanes"]["base"]["allowedLockfiles"],
                ["infra/flake.lock", "flake.lock"],
            )

            invalid_cases = [
                (
                    "unclassified_root_input",
                    mk_expr(
                        '[ { name = "remote"; subflakeInputs."./infra" = [ "nixpkgs" ]; inputs = [ "nixpkgs-remote" "infra" ]; commitTitle = "chore: update"; } ]'
                    ),
                    "infra.lib.ci: unclassified direct inputs in root flake: [addon]",
                ),
                (
                    "unclassified_subflake_input",
                    mk_expr(all_lane, sub_manual_nix=""),
                    "infra.lib.ci: unclassified direct inputs in subflake './infra': [oranc]",
                ),
                (
                    "duplicate_across_lanes_and_manual",
                    mk_expr(
                        """[
                          { name = "remote"; inputs = [ "nixpkgs-remote" "disko" ]; commitTitle = "chore: update remote"; }
                          { name = "base"; subflakeInputs."./infra" = [ "nixpkgs" ]; inputs = [ "infra" "addon" ]; commitTitle = "chore: update base"; }
                        ]"""
                    ),
                    "infra.lib.ci: direct input 'disko' in root flake is classified more than once",
                ),
                (
                    "unknown_misspelled_input",
                    mk_expr(
                        '[ { name = "all"; subflakeInputs."./infra" = [ "nixpkgs" ]; inputs = [ "nixpkgs-remotee" "infra" "addon" ]; commitTitle = "chore: update"; } ]'
                    ),
                    "references unknown input 'nixpkgs-remotee' in root flake",
                ),
                (
                    "follows_input_in_lane",
                    mk_expr(
                        '[ { name = "all"; subflakeInputs."./infra" = [ "nixpkgs" ]; inputs = [ "nixpkgs" "nixpkgs-remote" "infra" "addon" ]; commitTitle = "chore: update"; } ]'
                    ),
                    "cannot include input 'nixpkgs' in root flake: 'nixpkgs' follows 'infra/nixpkgs'",
                ),
                (
                    "follows_input_in_manual",
                    mk_expr(all_lane, manual_nix='[ "disko" "nixpkgs" ]'),
                    "cannot include input 'nixpkgs' in root flake: 'nixpkgs' follows 'infra/nixpkgs'",
                ),
                (
                    "ignore_only_not_in_lane_inputs",
                    mk_expr(
                        """[
                          { name = "remote"; inputs = [ "nixpkgs-remote" ]; ignoreOnlyInputs = [ "addon" ]; commitTitle = "chore: update remote"; }
                          { name = "base"; subflakeInputs."./infra" = [ "nixpkgs" ]; inputs = [ "infra" "addon" ]; commitTitle = "chore: update base"; }
                        ]"""
                    ),
                    "lane 'remote' ignoreOnlyInputs includes 'addon', which is not in lane 'remote' inputs",
                ),
                (
                    "undeclared_subflake",
                    mk_expr(
                        '[ { name = "all"; subflakeInputs = { "./infra" = [ "nixpkgs" ]; "./other" = [ "foo" ]; }; inputs = [ "nixpkgs-remote" "infra" "addon" ]; commitTitle = "chore: update"; } ]'
                    ),
                    "references undeclared subflake './other'",
                ),
                (
                    "lockfile_out_of_sync",
                    mk_expr(
                        '[ { name = "all"; subflakeInputs."./infra" = [ "nixpkgs" ]; inputs = [ "nixpkgs-remote" "infra" "addon" "extra-unlocked" ]; commitTitle = "chore: update"; } ]',
                        extra_root_input="extra-unlocked = {};",
                    ),
                    "lockfile inputs in flake.lock do not match declared flake inputs",
                ),
                (
                    "unknown_default_scope",
                    mk_expr(all_lane, default_scope_nix='"nonexistent"'),
                    "defaultScope 'nonexistent' is not one of the declared scopes",
                ),
                (
                    "unknown_scope_attribute",
                    mk_expr(all_lane, scope_body_nix="build = {}; bogusScopeAttr = true;"),
                    "unknown attributes in scopes.default: [bogusScopeAttr]",
                ),
                (
                    "missing_scope_build_attribute",
                    mk_expr(all_lane, scope_body_nix='description = "missing build";'),
                    "scopes.default must define 'build'",
                ),
                (
                    "unknown_vm_group_attribute",
                    mk_expr(
                        all_lane,
                        scope_body_nix='build = {}; vmGroups = [ { name = "vm-a"; checks = {}; bogusVmKey = 1; } ];',
                    ),
                    "unknown attributes in scopes.default.vmGroups entry 'vm-a': [bogusVmKey]",
                ),
                (
                    "unknown_lane_attribute",
                    mk_expr(
                        '[ { name = "all"; subflakeInputs."./infra" = [ "nixpkgs" ]; inputs = [ "nixpkgs-remote" "infra" "addon" ]; allowedLockfiles = []; commitTitle = "chore: update"; } ]'
                    ),
                    "unknown attributes in update lane 'all': [allowedLockfiles]",
                ),
            ]
            for label, expr, expected_error in invalid_cases:
                with self.subTest(case=label):
                    res = eval_nix_expr(expr)
                    self.assertNotEqual(res.returncode, 0, f"Expected {label} to fail evaluation")
                    self.assertIn(expected_error, res.stderr)

    def test_explain_and_verify_failure_diagnostics(self):
        human = subprocess.run(
            [*NIX_CI, "explain", "--project-dir", str(ROOT)],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        checks.expect(bool(human.strip()), "display")

        lock_before = (ROOT / "flake.lock").read_bytes()
        meta_raw = subprocess.run(
            [
                *NIX_CI,
                "explain",
                "--project-dir",
                str(ROOT),
                "--override-input",
                "infra",
                f"path:{ROOT / 'infra'}",
                "--json",
            ],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        self.assertEqual((ROOT / "flake.lock").read_bytes(), lock_before)
        meta = json.loads(meta_raw)
        self.assertEqual(meta["schemaVersion"], 1)
        self.assertIn(meta["defaultScope"], meta["scopes"])

        self.assertEqual(
            eval_mod.flake_ref_for(ROOT / "infra"),
            f"git+file://{ROOT.resolve()}?dir=infra",
        )
        with tempfile.TemporaryDirectory() as untracked_tmp:
            untracked_dir = Path(untracked_tmp).resolve()

            # Built nix-ci store output must remain bit-for-bit immutable even on a writable store (root CAP_DAC_OVERRIDE).
            nix_ci_bin = shutil.which("nix-ci") if not os.access(ROOT, os.W_OK) else None
            if nix_ci_bin is None:
                ci_tools_out = subprocess.check_output(
                    [
                        "nix",
                        "build",
                        "--no-link",
                        "--no-write-lock-file",
                        "--print-out-paths",
                        str(ROOT / "infra") + "#ci-tools",
                    ],
                    cwd=ROOT,
                    text=True,
                ).strip()
                nix_ci_store = (Path(ci_tools_out) / "bin/nix-ci").resolve().parent.parent
            else:
                nix_ci_store = Path(nix_ci_bin).resolve().parent.parent
            writable_nix_ci = untracked_dir / "writable-nix-ci"
            shutil.copytree(nix_ci_store, writable_nix_ci, symlinks=True)
            for entry in (writable_nix_ci, *writable_nix_ci.rglob("*")):
                if not entry.is_symlink():
                    entry.chmod(entry.stat().st_mode | stat.S_IWUSR)
            wrapper_text = (writable_nix_ci / "bin/nix-ci").read_text(encoding="utf-8")
            py_match = re.search(
                r'^exec (\S+/bin/python3) -IB "\$self_root/libexec/infra/ci"',
                wrapper_text,
                re.MULTILINE,
            )
            self.assertIsNotNone(py_match, wrapper_text)
            nix_ci_python = py_match.group(1)
            hash_before = subprocess.check_output(["nix", "hash", "path", str(writable_nix_ci)], text=True).strip()
            subprocess.run([str(writable_nix_ci / "bin/nix-ci"), "--help"], check=True, stdout=subprocess.DEVNULL)
            subprocess.run(
                [
                    nix_ci_python,
                    "-I",
                    "-c",
                    f"import sys; sys.path.insert(0, {str(writable_nix_ci / 'libexec/infra/ci')!r}); import cache, evaluate",
                ],
                check=True,
            )
            hash_after = subprocess.check_output(["nix", "hash", "path", str(writable_nix_ci)], text=True).strip()
            self.assertEqual(hash_after, hash_before)

            (untracked_dir / "flake.nix").write_text("{ outputs = _: {}; }\n", encoding="utf-8")
            self.assertEqual(eval_mod.flake_ref_for(untracked_dir), f"path:{untracked_dir}")

            (untracked_dir / "infra/nix").mkdir(parents=True)
            (untracked_dir / "infra/nix/ci.nix").write_bytes((ROOT / "infra/nix/ci.nix").read_bytes())
            (untracked_dir / "flake.nix").write_text(
                "{\n"
                "  outputs = inputs@{ self }: {\n"
                "    lib.ci = (import ./infra/nix/ci.nix {}).mkProject {\n"
                "      flake = self;\n"
                "      inherit inputs;\n"
                "      lockFile = null;\n"
                "      cacheConfig = null;\n"
                "      scopes.default.build = {};\n"
                "      update.lanes = [];\n"
                "    };\n"
                "  };\n"
                "}\n",
                encoding="utf-8",
            )
            null_cache = subprocess.run(
                [
                    "bash",
                    str(ROOT / "infra/scripts/nix-cache.sh"),
                    "print",
                    "--project-dir",
                    str(untracked_dir),
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(null_cache.returncode, 0)
            self.assertIn("outputs.lib.ci.cacheConfig is null", null_cache.stderr)

            # Failed verification preserves the temporary diagnostics directory.
            broken_dir = untracked_dir / "broken-flake"
            broken_dir.mkdir()
            (broken_dir / "flake.nix").write_text(
                '{ outputs = _: { checks.x86_64-linux.bad = throw "boom"; }; }\n',
                encoding="utf-8",
            )
            stderr_buf = io.StringIO()
            preserved_dir = None
            try:
                with redirect_stderr(stderr_buf):
                    with self.assertRaises(RuntimeError) as ctx:
                        eval_mod.verify_project(project_dir=broken_dir, state=None)
                match = re.search(r"Diagnostics preserved at: (\S+)", stderr_buf.getvalue())
                self.assertIsNotNone(match, stderr_buf.getvalue())
                preserved_dir = Path(match.group(1))
                self.assertTrue(preserved_dir.is_dir())
                self.assertTrue(any("Diagnostics preserved at:" in n for n in getattr(ctx.exception, "__notes__", ())))
                events = [
                    json.loads(line)
                    for line in (preserved_dir / "timings.jsonl").read_text(encoding="utf-8").splitlines()
                ]
                self.assertEqual(events[0]["phase"], "flake-check")
                self.assertNotEqual(events[0]["returncode"], 0)
            finally:
                if preserved_dir is not None:
                    shutil.rmtree(preserved_dir, ignore_errors=True)

    def test_needs_candidate_ignore_only_inputs(self):
        names = ("sing-box-geosite", "sing-box-geoip", "arkenfox-userjs")
        ignore_only = ["sing-box-geosite", "sing-box-geoip"]
        baseline = {
            "version": 7,
            "root": "root",
            "nodes": {
                "root": {"inputs": {name: name for name in names}},
                **{
                    name: {
                        "flake": False,
                        "locked": {
                            "rev": "0" * 40,
                            "narHash": "sha256-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
                            "lastModified": 1,
                            "type": "github",
                            "owner": "fixture",
                            "repo": name,
                        },
                    }
                    for name in names
                },
            },
        }
        self.assertFalse(update_mod.needs_candidate(baseline, copy.deepcopy(baseline), ignore_only))

        rules_only = copy.deepcopy(baseline)
        for name in names[:2]:
            rules_only["nodes"][name]["locked"].update(
                rev="1" * 40,
                narHash="sha256-BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=",
                lastModified=2,
                revCount=5,
            )
        self.assertFalse(update_mod.needs_candidate(baseline, rules_only, ignore_only))

        mixed = copy.deepcopy(rules_only)
        mixed["nodes"]["arkenfox-userjs"]["locked"]["rev"] = "1" * 40
        self.assertTrue(update_mod.needs_candidate(baseline, mixed, ignore_only))

        source_changed = copy.deepcopy(rules_only)
        source_changed["nodes"]["sing-box-geosite"]["locked"]["repo"] = "different-source"
        self.assertTrue(update_mod.needs_candidate(baseline, source_changed, ignore_only))

    def test_github_subtree_comparison(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = init_git_repo(Path(temporary) / "core")
            (repo / "infra").mkdir()
            (repo / "infra/flake.nix").write_text("{}")
            git(repo, "add", "--", "infra/flake.nix")
            git_commit(repo, "add infra")
            source = {"type": "github", "owner": "fixture", "repo": "core", "dir": "infra"}

            def lock():
                return {"nodes": {"core": {"locked": source | {"rev": git(repo, "rev-parse", "HEAD")}}}}

            before = lock()
            (repo / "README").write_text("project")
            git(repo, "add", "--", "README")
            git_commit(repo, "document project")
            with patch.dict(os.environ, {
                "GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"url.{repo.as_uri()}.insteadOf",
                "GIT_CONFIG_VALUE_0": "https://github.com/fixture/core.git",
                "GITHUB_TOKEN": "fixture",
            }):
                self.assertFalse(update_mod.needs_candidate(before, lock(), []))
                (repo / "infra/flake.nix").write_text("{ outputs = _: {}; }")
                git(repo, "add", "--", "infra/flake.nix")
                git_commit(repo, "declare outputs")
                self.assertTrue(update_mod.needs_candidate(before, lock(), []))

    def test_multi_lock_transaction(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            project = init_git_repo(work / "project")
            (project / "infra").mkdir()
            paths = ["flake.lock", "infra/flake.lock", "new/flake.lock"]
            for path in paths[:2]:
                (project / path).write_text('{"nodes": {}}')
            git(project, "add", "--", *paths[:2])
            git_commit(project, "baseline")
            (project / "new").mkdir()
            policy = {
                "name": "base", "scope": "default", "commitTitle": "update", "branchPrefix": "automation/base",
                "targets": [{"flake": ".", "inputs": ["infra"]}, {"flake": "./infra", "inputs": ["base"]}],
                "allowedLockfiles": paths,
            }
            original_run = subprocess.run
            calls = []

            def run(command, **kwargs):
                if command[:3] != ["nix", "flake", "update"]:
                    return original_run(command, **kwargs)
                calls.append(command)
                if "--flake" not in command:
                    (project / paths[0]).write_text('{"nodes": {}, "version": 7}')
                else:
                    (project / paths[1]).write_text("invalid JSON")
                    (project / paths[2]).write_text("{}")
                    if fail_update:
                        raise subprocess.CalledProcessError(1, command)

            for fail_update in (True, False):
                calls.clear()
                with (
                    patch.object(update_mod, "load_lane_policy", return_value=(policy, "flake.lock")),
                    patch.object(subprocess, "run", side_effect=run),
                    self.assertRaises(subprocess.CalledProcessError if fail_update else json.JSONDecodeError),
                ):
                    update_mod.prepare(project_dir=project, state=work / "state", update_locks=True)
                self.assertEqual(len(calls), 2)
                self.assertEqual(git(project, "status", "--porcelain"), "")
                self.assertFalse((project / paths[2]).exists())
                self.assertFalse((work / "state/update.json").exists())

    def test_multi_lane_updates_bootstrap_override_and_dynamic_branch_merge(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            up_base, up_remote, up_addon, up_rules, up_manual, origin_bare, project = (
                work / name
                for name in (
                    "up-base",
                    "up-remote",
                    "up-addon",
                    "up-rules",
                    "up-manual",
                    "origin.git",
                    "project",
                )
            )

            def locked_rev(lock_path, name):
                lock = json.loads(lock_path.read_text(encoding="utf-8"))
                target = lock["nodes"][lock["root"]]["inputs"][name]
                if isinstance(target, list):
                    node = lock["root"]
                    for part in target:
                        node = lock["nodes"][node]["inputs"][part]
                    return lock["nodes"][node]["locked"]["rev"]
                return lock["nodes"][target]["locked"]["rev"]

            revs_v1 = {}
            for repo in (up_base, up_remote, up_addon, up_rules, up_manual):
                init_git_repo(repo, branch="main")
                (repo / "flake.nix").write_text("{ outputs = { self }: { lib.v = 1; }; }\n")
                git(repo, "add", "--", "flake.nix")
                git_commit(repo, "v1")
                revs_v1[repo.name] = git(repo, "rev-parse", "HEAD")

            init_git_repo(origin_bare, branch="main", bare=True)
            init_git_repo(project, branch="main")
            git(project, "remote", "add", "origin", str(origin_bare))

            def url_of(repo):
                return json.dumps(f"git+file://{repo}?ref=main")

            (project / "infra/nix").mkdir(parents=True)
            (project / "infra/nix/ci.nix").write_bytes((ROOT / "infra/nix/ci.nix").read_bytes())
            (project / "infra/flake.nix").write_text(
                "{\n"
                f"  inputs.nixpkgs.url = {url_of(up_base)};\n"
                f"  inputs.oranc.url = {url_of(up_manual)};\n"
                "  outputs = inputs@{ self, ... }: {\n"
                "    lib.ci = import ./nix/ci.nix { infra = self; };\n"
                "  };\n"
                "}\n",
                encoding="utf-8",
            )
            (project / "flake.nix").write_text(
                "{\n"
                '  inputs.infra.url = "./infra";\n'
                '  inputs.nixpkgs.follows = "infra/nixpkgs";\n'
                f"  inputs.nixpkgs-remote.url = {url_of(up_remote)};\n"
                f"  inputs.arkenfox-userjs = {{ url = {url_of(up_addon)}; flake = false; }};\n"
                f"  inputs.sing-box-geosite = {{ url = {url_of(up_rules)}; flake = false; }};\n"
                f"  inputs.disko.url = {url_of(up_manual)};\n"
                "  outputs = inputs@{ self, ... }:\n"
                "    let inherit (inputs.infra.lib.ci) mkProject;\n"
                "    in {\n"
                "      lib.ci = mkProject {\n"
                "        flake = self;\n"
                "        inherit inputs;\n"
                '        defaultScope = "laptop";\n'
                '        subflakes."./infra" = {\n'
                "          inherit (inputs.infra) inputs;\n"
                "          lockFile = ./infra/flake.lock;\n"
                '          lockfileRel = "infra/flake.lock";\n'
                "        };\n"
                "        scopes = { laptop.build = {}; remote.build = {}; };\n"
                "        update = {\n"
                "          lanes = [\n"
                '            { name = "remote"; scope = "remote"; inputs = [ "nixpkgs-remote" ]; commitTitle = "chore: update remote flake inputs"; }\n'
                '            { name = "laptop-addons"; scope = "laptop"; inputs = [ "arkenfox-userjs" "sing-box-geosite" ]; ignoreOnlyInputs = [ "sing-box-geosite" ]; commitTitle = "chore: update laptop addon flake inputs"; }\n'
                '            { name = "laptop-base"; scope = "laptop"; subflakeInputs."./infra" = [ "nixpkgs" ]; inputs = [ "infra" ]; commitTitle = "chore: update laptop base flake inputs"; }\n'
                "          ];\n"
                '          manualInputs = [ "disko" ];\n'
                '          subflakeManualInputs."./infra" = [ "oranc" ];\n'
                "        };\n"
                "      };\n"
                "    };\n"
                "}\n",
                encoding="utf-8",
            )
            git(project, "add", "--", "flake.nix", "infra/flake.nix", "infra/nix/ci.nix")
            subprocess.run(["nix", "flake", "lock", "./infra"], cwd=project, check=True, capture_output=True)
            git(project, "add", "-N", "--", "infra/flake.lock")
            subprocess.run(["nix", "flake", "lock"], cwd=project, check=True, capture_output=True)
            git(project, "add", "--", "infra/flake.lock", "flake.lock")
            git_commit(project, "initial multi-lane baseline")
            git(project, "push", "--quiet", "origin", "HEAD:refs/heads/main")

            missing_lane = subprocess.run(
                [*NIX_CI, "update", "prepare", "--project-dir", str(project), "--state", str(work / "no-lane")],
                cwd=project,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(missing_lane.returncode, 0)
            self.assertIn("--lane is required", missing_lane.stderr)

            unknown_lane = subprocess.run(
                [*NIX_CI, "update", "prepare", "--project-dir", str(project), "--lane", "bogus", "--state", str(work / "bad-lane")],
                cwd=project,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(unknown_lane.returncode, 0)
            self.assertIn("Unknown update lane 'bogus'", unknown_lane.stderr)

            revs_v2 = {}
            for repo in (up_base, up_remote, up_rules, up_manual):
                (repo / "flake.nix").write_text("{ outputs = { self }: { lib.v = 2; }; }\n")
                git(repo, "add", "--", "flake.nix")
                git_commit(repo, "v2")
                revs_v2[repo.name] = git(repo, "rev-parse", "HEAD")

            (project / "README.md").write_text("unrelated\n", encoding="utf-8")
            dirty_update_locks = subprocess.run(
                [*NIX_CI, "update", "prepare", "--update-locks", "--project-dir", str(project), "--lane", "remote", "--state", str(work / "dirty")],
                cwd=project,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(dirty_update_locks.returncode, 0)
            self.assertIn("Working tree must be clean before running --update-locks", dirty_update_locks.stderr)

            rejected = subprocess.run(
                [*NIX_CI, "update", "prepare", "--project-dir", str(project), "--lane", "remote", "--state", str(work / "rejected")],
                cwd=project,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(rejected.returncode, 0)
            (project / "README.md").unlink()

            fake_bin = work / "bin"
            fake_bin.mkdir()
            gh_state_path = work / "gh-state.json"
            gh_state_path.write_text(json.dumps({"default_branch": "main", "prs": []}), encoding="utf-8")
            fake_gh = fake_bin / "gh"
            fake_gh.write_text(
                f"#!{sys.executable}\n"
                "import json, subprocess, sys\n"
                "from pathlib import Path\n"
                f"ORIGIN = Path({str(origin_bare)!r})\n"
                f"STATE = Path({str(gh_state_path)!r})\n"
                "args = sys.argv[1:]\n"
                "data = json.loads(STATE.read_text())\n"
                "def git_bare(*cmd):\n"
                "    return subprocess.check_output(['git', f'--git-dir={ORIGIN}', *cmd], text=True).strip()\n"
                "if args[:1] == ['api']:\n"
                "    method, fields, endpoint, jq_expr, i = 'GET', {}, None, None, 1\n"
                "    while i < len(args):\n"
                "        a = args[i]\n"
                "        if a == '--method': method = args[i + 1]; i += 2\n"
                "        elif a in ('-f', '-F'): k, v = args[i + 1].split('=', 1); fields[k] = v; i += 2\n"
                "        elif a == '--jq': jq_expr = args[i + 1]; i += 2\n"
                "        else: endpoint = a; i += 1\n"
                "    if method == 'GET' and jq_expr == '.default_branch':\n"
                "        print(data['default_branch']); raise SystemExit(0)\n"
                "    if method == 'GET' and '/git/ref/heads/' in endpoint:\n"
                "        print(git_bare('rev-parse', 'refs/heads/' + endpoint.split('/git/ref/heads/', 1)[1])); raise SystemExit(0)\n"
                "    if method == 'PATCH' and '/git/refs/heads/' in endpoint:\n"
                "        if data.get('fail') == 'patch': raise SystemExit(1)\n"
                "        branch, sha = endpoint.split('/git/refs/heads/', 1)[1], fields['sha']\n"
                "        cur = git_bare('rev-parse', f'refs/heads/{branch}')\n"
                "        if data.get('patchAdvance'):\n"
                "            git_bare('update-ref', f'refs/heads/{branch}', data['patchAdvance'], cur)\n"
                "            raise SystemExit(1)\n"
                "        anc = subprocess.run(['git', f'--git-dir={ORIGIN}', 'merge-base', '--is-ancestor', cur, sha])\n"
                "        if fields.get('force') == 'false' and anc.returncode != 0: raise SystemExit(1)\n"
                "        git_bare('update-ref', f'refs/heads/{branch}', sha, cur)\n"
                "        for pr in data['prs']:\n"
                "            if pr['base'] == branch and pr['state'] == 'OPEN': pr['state'] = 'MERGED'\n"
                "        STATE.write_text(json.dumps(data)); print(json.dumps({'object': {'sha': sha}})); raise SystemExit(0)\n"
                "    if method == 'DELETE' and '/git/refs/heads/' in endpoint:\n"
                "        subprocess.run(['git', f'--git-dir={ORIGIN}', 'update-ref', '-d', 'refs/heads/' + endpoint.split('/git/refs/heads/', 1)[1]], check=False)\n"
                "        raise SystemExit(0)\n"
                "elif args[:2] == ['pr', 'list']:\n"
                "    head = args[args.index('--head') + 1]\n"
                "    base = args[args.index('--base') + 1]\n"
                "    print(json.dumps([p for p in data['prs'] if p['head'] == head and p['base'] == base])); raise SystemExit(0)\n"
                "elif args[:2] == ['pr', 'edit']:\n"
                "    pr = next(p for p in data['prs'] if p['url'] == args[2] and p['state'] == 'OPEN')\n"
                "    pr['body'] = Path(args[args.index('--body-file') + 1]).read_text()\n"
                "    STATE.write_text(json.dumps(data)); raise SystemExit(0)\n"
                "elif args[:2] == ['pr', 'create']:\n"
                "    if data.get('fail') == 'create': raise SystemExit(1)\n"
                "    base, head = args[args.index('--base') + 1], args[args.index('--head') + 1]\n"
                "    url = f'https://github.example/owner/repo/pull/{len(data[\"prs\"]) + 1}'\n"
                "    data['prs'].append({'url': url, 'base': base, 'head': head, 'state': 'OPEN', 'mergeCommit': None,\n"
                "                        'headRefOid': git_bare('rev-parse', f'refs/heads/{head}'),\n"
                "                        'body': Path(args[args.index('--body-file') + 1]).read_text()})\n"
                "    STATE.write_text(json.dumps(data)); print(url); raise SystemExit(0)\n"
                "elif args[:2] == ['pr', 'view']:\n"
                "    print(next(p['state'] for p in data['prs'] if p['url'] == args[2])); raise SystemExit(0)\n"
                "elif args[:2] == ['pr', 'close']:\n"
                "    for p in data['prs']:\n"
                "        if p['url'] == args[2]: p['state'] = 'CLOSED'\n"
                "    STATE.write_text(json.dumps(data)); raise SystemExit(0)\n"
                "raise SystemExit(f'Unhandled gh invocation: {args}')\n",
                encoding="utf-8",
            )
            fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IEXEC)

            base_env = {
                k: v for k, v in os.environ.items() if k not in ("NIX_CI_DEFAULT_BRANCH", "GITHUB_REF_NAME")
            }
            base_env.update(
                PATH=f"{fake_bin}:{base_env.get('PATH', '')}",
                GITHUB_REPOSITORY="owner/repo",
                GITHUB_RUN_ID="42",
                GITHUB_RUN_ATTEMPT="1",
            )

            def run_prepare(checkout, lane, tag):
                st, out = work / f"state-{lane}-{tag}" / "update", work / f"out-{lane}-{tag}"
                subprocess.run(
                    [*NIX_CI, "update", "prepare", "--update-locks", "--project-dir", str(checkout), "--lane", lane, "--state", str(st)],
                    cwd=checkout,
                    env=base_env | {"GITHUB_OUTPUT": str(out)},
                    check=True,
                    capture_output=True,
                    text=True,
                )
                outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
                rec = json.loads((st / "update.json").read_text()) if (st / "update.json").exists() else None
                return st, rec, outputs

            # Lane 1: remote updates ONLY nixpkgs-remote and merges dynamically into 'main'.
            st_remote, rec_remote, out_remote = run_prepare(project, "remote", "1")
            self.assertEqual(out_remote["changed"], "true")
            self.assertEqual(out_remote["scope"], "remote")
            self.assertEqual(rec_remote["lockfiles"], ["flake.lock"])
            self.assertEqual(locked_rev(project / "flake.lock", "nixpkgs-remote"), revs_v2["up-remote"])
            self.assertEqual(locked_rev(project / "infra/flake.lock", "nixpkgs"), revs_v1["up-base"])
            self.assertEqual(locked_rev(project / "flake.lock", "disko"), revs_v1["up-manual"])

            merge_out_1, merge_sum_1 = work / "merge-out-1", work / "merge-sum-1.md"
            upgrade_timings(st_remote.parent, rec_remote)
            merge_command = ["bash", str(ROOT / "infra/ci/runner.sh"), "merge-candidate"]
            merge_env = base_env | {
                "INPUT_UPGRADE": "true", "NIX_CI_STATE": str(st_remote.parent), "NIX_CI_INFRA_DIR": str(ROOT / "infra"),
                "NIX_CI_PROJECT_DIR": str(project),
            }
            rejected = subprocess.run(merge_command, env=merge_env, capture_output=True, text=True)
            self.assertIn("Missing complete upgrade verification", rejected.stderr)
            summary = work / "finalize-summary.md"
            subprocess.run(
                ["bash", str(ROOT / "infra/ci/runner.sh"), "finalize-report"],
                env=merge_env | {
                    "VM_GROUPS_JSON": '["vm-fixture"]', "VM_TIMINGS_DIR": str(st_remote.parent),
                    "GITHUB_STEP_SUMMARY": str(summary),
                },
                check=True,
                capture_output=True,
            )
            for failure in ("create", "patch"):
                data = json.loads(gh_state_path.read_text())
                gh_state_path.write_text(json.dumps(data | {"fail": failure}))
                failed = subprocess.run(merge_command, env=merge_env, capture_output=True, text=True)
                self.assertNotEqual(failed.returncode, 0)
                self.assertEqual(git(origin_bare, "branch", "--list", rec_remote["branch"]), "")
                self.assertEqual(git(origin_bare, "rev-parse", "refs/heads/main"), rec_remote["base"])
            data = json.loads(gh_state_path.read_text())
            self.assertEqual([pr["state"] for pr in data["prs"]], ["CLOSED"])
            gh_state_path.write_text(json.dumps(data | {"fail": None}))
            subprocess.run(
                merge_command,
                cwd=project,
                env=merge_env | {"GITHUB_OUTPUT": str(merge_out_1), "GITHUB_STEP_SUMMARY": str(merge_sum_1)},
                check=True,
                capture_output=True,
                text=True,
            )
            m1_vals = dict(line.split("=", 1) for line in merge_out_1.read_text().splitlines())
            self.assertEqual((m1_vals["merged"], m1_vals["target_branch"], m1_vals["sha"]), ("true", "main", rec_remote["head"]))
            self.assertEqual(git(origin_bare, "rev-parse", "refs/heads/main"), rec_remote["head"])
            subprocess.run(merge_command, env=merge_env, check=True, capture_output=True)
            prs = json.loads(gh_state_path.read_text())["prs"]
            self.assertEqual([pr["state"] for pr in prs], ["CLOSED", "MERGED"])
            self.assertEqual(m1_vals["pr"], prs[1]["url"])
            self.assertEqual(git(origin_bare, "branch", "--list", rec_remote["branch"]), "")
            for text in (prs[1]["body"], summary.read_text()):
                self.assertIn("### Upgrade warnings", text)
                self.assertIn("`lint` — Format warning", text)
                self.assertIn("`vm` — VM warning", text)
            checks.expect(merge_sum_1.is_file() and bool(merge_sum_1.read_text().strip()), "display")

            # Lane 2a: rules-only change is ignored and restores a clean working tree.
            checkout_2 = work / "checkout-2"
            git(work, "clone", "--quiet", "--branch", "main", str(origin_bare), str(checkout_2))
            _st_2a, rec_2a, out_2a = run_prepare(checkout_2, "laptop-addons", "rules-only")
            self.assertEqual(out_2a["changed"], "false")
            self.assertIsNone(rec_2a)
            self.assertEqual(git(checkout_2, "status", "--porcelain"), "")

            # Lane 2b: advancing arkenfox-userjs commits both addon and rules in the same checkout.
            (up_addon / "flake.nix").write_text("{ outputs = { self }: { lib.v = 2; }; }\n")
            git(up_addon, "add", "--", "flake.nix")
            git_commit(up_addon, "v2")
            revs_v2["up-addon"] = git(up_addon, "rev-parse", "HEAD")

            st_2b, rec_2b, out_2b = run_prepare(checkout_2, "laptop-addons", "mixed")
            self.assertEqual(out_2b["changed"], "true")
            self.assertEqual(locked_rev(checkout_2 / "flake.lock", "arkenfox-userjs"), revs_v2["up-addon"])
            self.assertEqual(locked_rev(checkout_2 / "flake.lock", "sing-box-geosite"), revs_v2["up-rules"])
            data = json.loads(gh_state_path.read_text())
            data["prs"].append({
                "state": "OPEN", "url": "https://github.example/owner/repo/pull/3", "base": "main",
                "head": rec_2b["branch"], "headRefOid": rec_2b["head"], "body": "pending",
            })
            gh_state_path.write_text(json.dumps(data))
            subprocess.run(
                [*NIX_CI, "update", "merge", "--project-dir", str(checkout_2), "--state", str(st_2b)],
                cwd=checkout_2,
                env=base_env,
                check=True,
                capture_output=True,
                text=True,
            )

            prs = json.loads(gh_state_path.read_text())["prs"]
            self.assertEqual(len(prs), 3)
            self.assertIn(rec_2b["head"], prs[-1]["body"])
            self.assertNotIn("### Upgrade warnings", prs[-1]["body"])

            # The earlier lane is still merged after another verified fast-forward.
            git(project, "push", "--quiet", "origin", f"HEAD:refs/heads/{rec_remote['branch']}")
            retry_out = work / "retry-output"
            with patch.dict(os.environ, merge_env | {"GITHUB_OUTPUT": str(retry_out)}):
                retry = update_mod.merge(project_dir=project, state=st_remote, timings=st_remote.parent / "timings.jsonl")
            self.assertTrue(retry["merged"])
            self.assertEqual(retry["pr"], m1_vals["pr"])
            self.assertEqual(dict(line.split("=", 1) for line in retry_out.read_text().splitlines()), m1_vals)
            self.assertEqual(git(origin_bare, "rev-parse", "refs/heads/main"), rec_2b["head"])
            self.assertEqual(git(origin_bare, "branch", "--list", rec_remote["branch"]), "")

            # Lane 3: laptop-base updates both infra/flake.lock and flake.lock while manual inputs stay pinned.
            checkout_3 = work / "checkout-3"
            git(work, "clone", "--quiet", "--branch", "main", str(origin_bare), str(checkout_3))
            st_3, rec_3, out_3 = run_prepare(checkout_3, "laptop-base", "base")
            self.assertEqual(out_3["changed"], "true")
            self.assertEqual(sorted(rec_3["lockfiles"]), ["flake.lock", "infra/flake.lock"])
            self.assertEqual(locked_rev(checkout_3 / "infra/flake.lock", "nixpkgs"), revs_v2["up-base"])
            self.assertEqual(locked_rev(checkout_3 / "flake.lock", "nixpkgs"), revs_v2["up-base"])
            self.assertEqual(locked_rev(checkout_3 / "flake.lock", "disko"), revs_v1["up-manual"])

            # Concurrent advance on remote 'main' fails stale merge with merged=false.
            writer = work / "concurrent-writer"
            git(work, "clone", "--quiet", "--branch", "main", str(origin_bare), str(writer))
            (writer / "NOTES.md").write_text("concurrent commit on main\n", encoding="utf-8")
            git(writer, "add", "--", "NOTES.md")
            git_commit(writer, "concurrent main advance")
            concurrent_sha = git(writer, "rev-parse", "HEAD")
            git(writer, "push", "--quiet", "origin", "HEAD:refs/heads/main")

            stale_out, stale_summary = work / "stale-out", work / "stale-summary.md"
            stale_merge = subprocess.run(
                [*NIX_CI, "update", "merge", "--project-dir", str(checkout_3), "--state", str(st_3)],
                cwd=checkout_3,
                env=base_env | {"GITHUB_OUTPUT": str(stale_out), "GITHUB_STEP_SUMMARY": str(stale_summary)},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(stale_merge.returncode, 0)
            stale_vals = dict(line.split("=", 1) for line in stale_out.read_text().splitlines())
            self.assertEqual((stale_vals["merged"], stale_vals["remote_head"]), ("false", concurrent_sha))
            checks.expect(stale_summary.is_file() and "laptop-base" in stale_summary.read_text(), "display")

            # Advance the target between the initial read and PATCH, with and without the candidate.
            git(writer, "fetch", "--quiet", str(checkout_3), "HEAD")
            git(writer, "checkout", "--quiet", "--detach", "FETCH_HEAD")
            (writer / "after").write_text("advance after verified candidate")
            git(writer, "add", "--", "after")
            git_commit(writer, "after candidate")
            after = git(writer, "rev-parse", "HEAD")
            git(writer, "push", "--quiet", "origin", "HEAD:refs/heads/after")
            for target, advance, expected in (("includes", after, "true"), ("diverged", concurrent_sha, "false")):
                git(origin_bare, "update-ref", f"refs/heads/{target}", rec_3["base"])
                data = json.loads(gh_state_path.read_text())
                gh_state_path.write_text(json.dumps(data | {"patchAdvance": advance}))
                race_out, race_summary = work / f"{target}-out", work / f"{target}-summary"
                raced = subprocess.run(
                    [*NIX_CI, "update", "merge", "--project-dir", str(checkout_3), "--state", str(st_3)],
                    env=base_env | {
                        "NIX_CI_DEFAULT_BRANCH": target, "GITHUB_OUTPUT": str(race_out),
                        "GITHUB_STEP_SUMMARY": str(race_summary),
                    }, capture_output=True, text=True,
                )
                self.assertEqual(raced.returncode == 0, expected == "true", raced.stderr)
                vals = dict(line.split("=", 1) for line in race_out.read_text().splitlines())
                self.assertEqual((vals["merged"], vals["sha"], vals["target_branch"]), (expected, rec_3["head"], target))
                self.assertIn(rec_3["head"], race_summary.read_text())
                self.assertEqual(git(origin_bare, "rev-parse", f"refs/heads/{target}"), advance)
                self.assertEqual(git(origin_bare, "branch", "--list", rec_3["branch"]), "")
                self.assertEqual(json.loads(gh_state_path.read_text())["prs"][-1]["state"], "CLOSED")

            # Bootstrap overrides allow lane discovery when the pinned core lacks mkProject.
            core_origin = init_git_repo(work / "nixos-config", branch="main")
            (core_origin / "infra").mkdir()
            (core_origin / "infra/flake.nix").write_text("{ outputs = _: { lib = {}; }; }\n", encoding="utf-8")
            git(core_origin, "add", "--", "infra/flake.nix")
            git_commit(core_origin, "legacy infra without lib.ci")
            legacy_core_rev = git(core_origin, "rev-parse", "HEAD")

            ext_addon = init_git_repo(work / "ext-addon", branch="main")
            (ext_addon / "flake.nix").write_text("{ outputs = { self }: { lib.v = 1; }; }\n", encoding="utf-8")
            git(ext_addon, "add", "--", "flake.nix")
            git_commit(ext_addon, "addon v1")

            ext_consumer = init_git_repo(work / "ext-consumer", branch="main")
            (ext_consumer / "flake.nix").write_text(
                "{\n"
                f'  inputs.core.url = "git+file://{core_origin}?ref=main&dir=infra";\n'
                f'  inputs.addon.url = "git+file://{ext_addon}?ref=main";\n'
                "  outputs = inputs@{ self, core, ... }: {\n"
                "    lib.ci = core.lib.ci.mkProject {\n"
                "      flake = self;\n"
                "      inherit inputs;\n"
                "      scopes.default.build = {};\n"
                "      update.lanes = [\n"
                '        { name = "tools"; inputs = [ "addon" ]; commitTitle = "chore: update tools"; }\n'
                '        { name = "base"; inputs = [ "core" ]; commitTitle = "chore: update core"; }\n'
                "      ];\n"
                "    };\n"
                "  };\n"
                "}\n",
                encoding="utf-8",
            )
            git(ext_consumer, "add", "--", "flake.nix")
            subprocess.run(["nix", "flake", "lock"], cwd=ext_consumer, check=True, capture_output=True)
            git(ext_consumer, "add", "--", "flake.lock")
            git_commit(ext_consumer, "pinned to legacy core")
            ext_baseline_head = git(ext_consumer, "rev-parse", "HEAD")
            self.assertEqual(locked_rev(ext_consumer / "flake.lock", "core"), legacy_core_rev)

            # Advance both ext_addon and core_origin.
            (ext_addon / "flake.nix").write_text("{ outputs = { self }: { lib.v = 2; }; }\n", encoding="utf-8")
            git(ext_addon, "add", "--", "flake.nix")
            git_commit(ext_addon, "addon v2")
            modern_addon_rev = git(ext_addon, "rev-parse", "HEAD")

            (core_origin / "infra/nix").mkdir(parents=True)
            (core_origin / "infra/nix/ci.nix").write_bytes((ROOT / "infra/nix/ci.nix").read_bytes())
            (core_origin / "infra/flake.nix").write_text(
                "{ outputs = { self }: { lib.ci = import ./nix/ci.nix { infra = self; }; }; }\n",
                encoding="utf-8",
            )
            git(core_origin, "add", "--", "infra/flake.nix", "infra/nix/ci.nix")
            git_commit(core_origin, "modern infra with mkProject")
            modern_core_rev = git(core_origin, "rev-parse", "HEAD")

            with self.assertRaises(RuntimeError):
                eval_mod.load_ci_metadata(ext_consumer)

            # The candidate must evaluate without bootstrap overrides.
            tools_fail_state = work / "ext-tools-fail-state"
            with self.assertRaises(RuntimeError) as tools_err:
                update_mod.prepare(
                    project_dir=ext_consumer,
                    state=tools_fail_state,
                    lane="tools",
                    update_locks=True,
                    bootstrap_override_inputs=[("core", f"path:{core_origin / 'infra'}")],
                )
            self.assertIn("advance the CI infrastructure input lane first", str(tools_err.exception))
            self.assertEqual(git(ext_consumer, "status", "--porcelain"), "")
            self.assertEqual(git(ext_consumer, "rev-parse", "HEAD"), ext_baseline_head)
            self.assertFalse((tools_fail_state / "update.json").exists())

            boot_res = update_mod.prepare(
                project_dir=ext_consumer,
                state=work / "ext-bootstrap-state",
                lane="base",
                update_locks=True,
                bootstrap_override_inputs=[("core", f"path:{core_origin / 'infra'}")],
            )
            self.assertTrue(boot_res["changed"])
            self.assertEqual(locked_rev(ext_consumer / "flake.lock", "core"), modern_core_rev)
            self.assertEqual(eval_mod.load_ci_metadata(ext_consumer)["schemaVersion"], 1)

            tools_ok_res = update_mod.prepare(
                project_dir=ext_consumer,
                state=work / "ext-tools-ok-state",
                lane="tools",
                update_locks=True,
            )
            self.assertTrue(tools_ok_res["changed"])
            self.assertEqual(locked_rev(ext_consumer / "flake.lock", "addon"), modern_addon_rev)

            (core_origin / "README").write_text("outside the flake\n")
            git(core_origin, "add", "--", "README")
            git_commit(core_origin, "update root documentation")
            _, record, outputs = run_prepare(ext_consumer, "base", "same-tree")
            self.assertEqual(outputs["changed"], "false")
            self.assertIsNone(record)
            self.assertEqual(git(ext_consumer, "status", "--porcelain"), "")
            self.assertEqual(locked_rev(ext_consumer / "flake.lock", "core"), modern_core_rev)

            root_rev = git(core_origin, "rev-parse", "HEAD")
            source = {"type": "path", "path": str(core_origin)}
            before = {"nodes": {"core": {"original": {"dir": "infra"}, "locked": source | {"rev": modern_core_rev}}}}
            after = copy.deepcopy(before)
            after["nodes"]["core"]["locked"]["rev"] = root_rev
            self.assertFalse(update_mod.needs_candidate(before, after, []))
            after["nodes"]["core"]["locked"]["rev"] = "0" * 40
            self.assertTrue(update_mod.needs_candidate(before, after, []))

            (core_origin / "infra/README").write_text("inside the flake\n")
            git(core_origin, "add", "--", "infra/README")
            git_commit(core_origin, "update infra documentation")
            _, record, outputs = run_prepare(ext_consumer, "base", "new-tree")
            self.assertEqual(outputs["changed"], "true")
            self.assertEqual(record["lockfiles"], ["flake.lock"])
            self.assertEqual(locked_rev(ext_consumer / "flake.lock", "core"), git(core_origin, "rev-parse", "HEAD"))

    def test_distributed_bundle_handoff_runner_finalize_and_diagnostics(self):
        runner_sh = str(ROOT / "infra/ci/runner.sh")
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            origin_bare = init_git_repo(work / "origin.git", branch="main", bare=True)
            stage1_repo = init_git_repo(work / "stage1-repo", branch="main")
            git(stage1_repo, "remote", "add", "origin", str(origin_bare))
            (stage1_repo / "infra/nix").mkdir(parents=True)
            (stage1_repo / "infra/nix/ci.nix").write_bytes((ROOT / "infra/nix/ci.nix").read_bytes())

            baseline_lock = {
                "version": 7,
                "root": "root",
                "nodes": {
                    "root": {"inputs": {"addon": "addon"}},
                    "addon": {
                        "flake": False,
                        "locked": {
                            "rev": "a" * 40,
                            "narHash": "sha256-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
                            "lastModified": 1,
                            "type": "github",
                            "owner": "fixture",
                            "repo": "addon",
                        },
                        "original": {"type": "github", "owner": "fixture", "repo": "addon"},
                    },
                },
            }
            (stage1_repo / "flake.nix").write_text(
                "{\n"
                '  inputs.addon = { url = "github:fixture/addon"; flake = false; };\n'
                "  outputs = inputs@{ self, ... }:\n"
                "    let ciLib = import ./infra/nix/ci.nix {};\n"
                "    in {\n"
                "      lib.ci = ciLib.mkProject {\n"
                "        flake = self;\n"
                "        inherit inputs;\n"
                "        scopes.default.build = {};\n"
                '        update.lanes = [{ name = "addons"; inputs = [ "addon" ]; commitTitle = "chore: update addon"; }];\n'
                "      };\n"
                "    };\n"
                "}\n",
                encoding="utf-8",
            )
            (stage1_repo / "flake.lock").write_text(json.dumps(baseline_lock), encoding="utf-8")
            git(stage1_repo, "add", "--", "flake.nix", "flake.lock", "infra/nix/ci.nix")
            git_commit(stage1_repo, "baseline")
            base_sha = git(stage1_repo, "rev-parse", "HEAD")
            git(stage1_repo, "push", "--quiet", "origin", "HEAD:refs/heads/main")

            updated_lock = copy.deepcopy(baseline_lock)
            updated_lock["nodes"]["addon"]["locked"]["rev"] = "b" * 40
            (stage1_repo / "flake.lock").write_text(json.dumps(updated_lock), encoding="utf-8")

            prep_state = work / "stage1-update"
            subprocess.run(
                [*NIX_CI, "update", "prepare", "--project-dir", str(stage1_repo), "--lane", "addons", "--state", str(prep_state)],
                cwd=stage1_repo,
                env=os.environ | {"GITHUB_RUN_ID": "99", "GITHUB_RUN_ATTEMPT": "2"},
                check=True,
                capture_output=True,
                text=True,
            )
            rec = json.loads((prep_state / "update.json").read_text(encoding="utf-8"))
            self.assertTrue((prep_state / "candidate.bundle").is_file())
            self.assertEqual(git(origin_bare, "rev-parse", "refs/heads/main"), base_sha)

            writer = work / "writer"
            git(work, "clone", "--quiet", "--branch", "main", str(origin_bare), str(writer))
            (writer / "CONCURRENT.txt").write_text("race\n", encoding="utf-8")
            git(writer, "add", "--", "CONCURRENT.txt")
            git_commit(writer, "concurrent commit")
            git(writer, "push", "--quiet", "origin", "HEAD:refs/heads/main")

            stage3_repo = work / "stage3-repo"
            git(work, "clone", "--quiet", "--branch", "main", str(origin_bare), str(stage3_repo))

            (stage3_repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
            dirty_apply = subprocess.run(
                [*NIX_CI, "update", "apply", "--project-dir", str(stage3_repo), "--state", str(prep_state)],
                cwd=stage3_repo,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(dirty_apply.returncode, 0)
            self.assertIn("Working tree must be clean", dirty_apply.stderr)
            (stage3_repo / "dirty.txt").unlink()

            mismatch_apply = subprocess.run(
                [*NIX_CI, "update", "apply", "--project-dir", str(stage3_repo), "--state", str(prep_state), "--expected-head", "0" * 40],
                cwd=stage3_repo,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(mismatch_apply.returncode, 0)
            self.assertIn("Candidate head mismatch", mismatch_apply.stderr)

            corrupt_state = work / "corrupt-update"
            corrupt_state.mkdir()
            (corrupt_state / "update.json").write_text((prep_state / "update.json").read_text(encoding="utf-8"))
            (corrupt_state / "candidate.bundle").write_text("not a git bundle\n", encoding="utf-8")
            corrupt_apply = subprocess.run(
                [*NIX_CI, "update", "apply", "--project-dir", str(stage3_repo), "--state", str(corrupt_state)],
                cwd=stage3_repo,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(corrupt_apply.returncode, 0)
            self.assertIn("git bundle verify failed", corrupt_apply.stderr)

            apply_out = work / "apply-output"
            subprocess.run(
                [*NIX_CI, "update", "apply", "--project-dir", str(stage3_repo), "--state", str(prep_state), "--expected-head", rec["head"]],
                cwd=stage3_repo,
                env=os.environ | {"GITHUB_OUTPUT": str(apply_out)},
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(git(stage3_repo, "rev-parse", "HEAD"), rec["head"])
            self.assertEqual(git(stage3_repo, "rev-parse", "HEAD^"), base_sha)
            self.assertFalse((stage3_repo / "CONCURRENT.txt").exists())

            names_out = work / "names-output"
            subprocess.run(
                ["bash", runner_sh, "resolve-names", "--mode", "update"],
                env=os.environ
                | {
                    "GITHUB_OUTPUT": str(names_out),
                    "GITHUB_RUN_ATTEMPT": "2",
                    "INPUT_LANE": "addons",
                    "INPUT_ARTIFACT_PREFIX": "diagnostics-update",
                },
                check=True,
            )
            names_vals = dict(line.split("=", 1) for line in names_out.read_text().splitlines())
            self.assertEqual(names_vals["diagnostics-prefix"], "diagnostics-update-addons")

            drv_a = "/nix/store/11111111111111111111111111111111-pkg-a.drv"
            drv_vm = "/nix/store/22222222222222222222222222222222-vm-alpha.drv"
            transfer_dir = work / "transfer"
            transfer_dir.mkdir(parents=True)
            (transfer_dir / "infra-rev").write_text("deadbeef" * 5 + "\n", encoding="utf-8")
            shutil.copytree(prep_state, transfer_dir / "update")
            manifest = {
                "groups": [
                    {"name": "build", "vm": None, "entries": [{"name": "pkg-a", "drv": drv_a, "outputs": [drv_a[:-4]], "vm": False}]},
                    {"name": "vm-alpha", "vm": "nixos", "entries": [{"name": "vm-alpha", "drv": drv_vm, "outputs": [drv_vm[:-4]], "vm": True}]},
                ]
            }
            (transfer_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (transfer_dir / "timings.jsonl").write_text(
                "".join(json.dumps(e) + "\n" for e in synthetic_group_events("build", "att-build", "pkg-a", drv_a)),
                encoding="utf-8",
            )

            runner_temp = work / "runner-temp"
            runner_temp.mkdir()
            gh_env_file, gh_out_file, step_summary = work / "gh-env", work / "gh-out", work / "step-summary.md"
            runner_base_env = os.environ | {
                "GITHUB_WORKSPACE": str(stage3_repo),
                "GITHUB_REPOSITORY": "owner/repo",
                "GITHUB_RUN_ID": "99",
                "GITHUB_RUN_ATTEMPT": "2",
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_ENV": str(gh_env_file),
                "GITHUB_OUTPUT": str(gh_out_file),
                "GITHUB_STEP_SUMMARY": str(step_summary),
                "NIX_CI_DEFAULT_BRANCH": "main",
                "NIX_CI_COMMIT_SHA": rec["head"],
            }
            subprocess.run(
                ["bash", runner_sh, "init", "--from-transfer", str(transfer_dir), "--stage", "finalize"],
                env=runner_base_env,
                check=True,
            )
            self.assertIn(f"NIX_CI_INFRA_SHA={'deadbeef' * 5}", gh_env_file.read_text(encoding="utf-8"))
            init_vals = dict(line.split("=", 1) for line in gh_out_file.read_text().splitlines())
            finalize_state = Path(init_vals["state-dir"])
            self.assertIn("build-users-group = nixbld", (finalize_state / "nix-base.conf").read_text().splitlines())
            once = finalize_state / "cache/signing-key.once"
            once.touch(mode=0o600)

            vm_timings_dir = work / "vm-timings"
            vm_timings_dir.mkdir()
            missing_vm_res = subprocess.run(
                ["bash", runner_sh, "finalize-report"],
                env=runner_base_env
                | {
                    "NIX_CI_STATE": str(finalize_state),
                    "NIX_CI_INFRA_DIR": str(ROOT / "infra"),
                    "VM_GROUPS_JSON": '["vm-alpha"]',
                    "VM_TIMINGS_DIR": str(vm_timings_dir),
                },
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(missing_vm_res.returncode, 0)
            self.assertIn("Missing Stage 2 timings file for VM group vm-alpha", missing_vm_res.stderr)

            vm_events = synthetic_group_events("vm-alpha", "att-vm-alpha", "vm-alpha", drv_vm, vm=True, seconds=12.0)
            (vm_timings_dir / "timings-vm-alpha.jsonl").write_text(
                "".join(json.dumps(event) + "\n" for event in vm_events),
                encoding="utf-8",
            )
            subprocess.run(
                ["bash", runner_sh, "finalize-report"],
                env=runner_base_env
                | {
                    "NIX_CI_STATE": str(finalize_state),
                    "NIX_CI_INFRA_DIR": str(ROOT / "infra"),
                    "VM_GROUPS_JSON": '["vm-alpha"]',
                    "VM_TIMINGS_DIR": str(vm_timings_dir),
                },
                check=True,
                capture_output=True,
                text=True,
            )
            merged_events = [
                json.loads(line)
                for line in (finalize_state / "timings.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            for event in vm_events:
                self.assertIn(event, merged_events)
            checks.expect(step_summary.is_file() and bool(step_summary.read_text().strip()), "display")

            subprocess.run(
                ["bash", runner_sh, "teardown"],
                env=runner_base_env
                | {
                    "NIX_CI_STATE": str(finalize_state),
                    "NIX_CI_INFRA_DIR": str(ROOT / "infra"),
                    "RENDER_SUMMARY": "never",
                },
                check=True,
                capture_output=True,
                text=True,
            )
            diag_dir = finalize_state / "diagnostics"
            self.assertFalse(once.exists())
            self.assertTrue((diag_dir / "manifest.json").is_file())
            self.assertTrue((diag_dir / "timings.jsonl").is_file())
            self.assertTrue((diag_dir / "update/update.json").is_file())
            self.assertTrue((diag_dir / "update/candidate.bundle").is_file())


if __name__ == "__main__":
    result = unittest.main(exit=checks.warnings is None).result
    if not result.wasSuccessful() or not result.testsRun or result.skipped:
        raise SystemExit(1)
    finish_precheck(checks)
