"""Exercise outputs.lib.ci compile-time input classification, explain CLI, multi-lane updates, and dynamic branch merges."""

import copy
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

from tests.support import ROOT


NIX_CI = [sys.executable, str(ROOT / "infra/ci")]
INFRA_CI_NIX = str(ROOT / "infra/nix/ci.nix")


def eval_nix_expr(expr, *, cwd=ROOT):
    return subprocess.run(
        ["nix", "eval", "--impure", "--json", "--expr", expr],
        cwd=cwd,
        capture_output=True,
        text=True,
    )


class UpdateContractAndCandidates(unittest.TestCase):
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
                        "infra": {"locked": {"type": "path", "path": "./infra"}},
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
                        "root": {
                            "inputs": {
                                "nixpkgs": "nixpkgs",
                                "oranc": "oranc",
                            }
                        },
                        "nixpkgs": {"locked": {"type": "github", "owner": "NixOS", "repo": "nixpkgs"}},
                        "oranc": {"locked": {"type": "github", "owner": "linyinfeng", "repo": "oranc"}},
                    },
                }),
                encoding="utf-8",
            )

            def mk_expr(
                update_nix,
                *,
                extra_root_input="",
                default_scope_nix='"default"',
                scope_body_nix='build = builtins.throw "scopes.default.build must stay lazy during metadata evaluation";',
            ):
                return f"""
                let
                  ciLib = import {json.dumps(INFRA_CI_NIX)};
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
                      inputs = {{
                        nixpkgs = {{}};
                        oranc = {{}};
                      }};
                      lockFile = {json.dumps(str(infra_lock))};
                      lockfileRel = "infra/flake.lock";
                    }};
                    defaultScope = {default_scope_nix};
                    scopes.default = {{
                      {scope_body_nix}
                    }};
                    update = {update_nix};
                  }};
                in project.metadata
                """

            # Valid baseline succeeds WITHOUT forcing scopes.default.build.
            valid_res = eval_nix_expr(
                mk_expr(
                    """
                    {
                      lanes = [
                        {
                          name = "remote";
                          inputs = [ "nixpkgs-remote" ];
                          commitTitle = "chore: update remote";
                        }
                        {
                          name = "base";
                          subflakeInputs."./infra" = [ "nixpkgs" ];
                          inputs = [ "infra" "addon" ];
                          commitTitle = "chore: update base";
                        }
                      ];
                      manualInputs = [ "disko" ];
                      subflakeManualInputs."./infra" = [ "oranc" ];
                    }
                    """
                )
            )
            self.assertEqual(valid_res.returncode, 0, valid_res.stderr)
            valid_meta = json.loads(valid_res.stdout)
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
                        """
                        {
                          lanes = [
                            {
                              name = "remote";
                              inputs = [ "nixpkgs-remote" "infra" ];
                              subflakeInputs."./infra" = [ "nixpkgs" ];
                              commitTitle = "chore: update";
                            }
                          ];
                          manualInputs = [ "disko" ];
                          subflakeManualInputs."./infra" = [ "oranc" ];
                        }
                        """
                    ),
                    "infra.lib.ci: unclassified direct inputs in root flake: [addon]",
                ),
                (
                    "unclassified_subflake_input",
                    mk_expr(
                        """
                        {
                          lanes = [
                            {
                              name = "all";
                              subflakeInputs."./infra" = [ "nixpkgs" ];
                              inputs = [ "nixpkgs-remote" "infra" "addon" ];
                              commitTitle = "chore: update";
                            }
                          ];
                          manualInputs = [ "disko" ];
                        }
                        """
                    ),
                    "infra.lib.ci: unclassified direct inputs in subflake './infra': [oranc]",
                ),
                (
                    "duplicate_across_lanes_and_manual",
                    mk_expr(
                        """
                        {
                          lanes = [
                            {
                              name = "remote";
                              inputs = [ "nixpkgs-remote" "disko" ];
                              commitTitle = "chore: update remote";
                            }
                            {
                              name = "base";
                              subflakeInputs."./infra" = [ "nixpkgs" ];
                              inputs = [ "infra" "addon" ];
                              commitTitle = "chore: update base";
                            }
                          ];
                          manualInputs = [ "disko" ];
                          subflakeManualInputs."./infra" = [ "oranc" ];
                        }
                        """
                    ),
                    "infra.lib.ci: direct input 'disko' in root flake is classified more than once",
                ),
                (
                    "unknown_misspelled_input",
                    mk_expr(
                        """
                        {
                          lanes = [
                            {
                              name = "all";
                              subflakeInputs."./infra" = [ "nixpkgs" ];
                              inputs = [ "nixpkgs-remotee" "infra" "addon" ];
                              commitTitle = "chore: update";
                            }
                          ];
                          manualInputs = [ "disko" ];
                          subflakeManualInputs."./infra" = [ "oranc" ];
                        }
                        """
                    ),
                    "references unknown input 'nixpkgs-remotee' in root flake",
                ),
                (
                    "follows_input_in_lane",
                    mk_expr(
                        """
                        {
                          lanes = [
                            {
                              name = "all";
                              subflakeInputs."./infra" = [ "nixpkgs" ];
                              inputs = [ "nixpkgs" "nixpkgs-remote" "infra" "addon" ];
                              commitTitle = "chore: update";
                            }
                          ];
                          manualInputs = [ "disko" ];
                          subflakeManualInputs."./infra" = [ "oranc" ];
                        }
                        """
                    ),
                    "cannot include input 'nixpkgs' in root flake: 'nixpkgs' follows 'infra/nixpkgs'",
                ),
                (
                    "follows_input_in_manual",
                    mk_expr(
                        """
                        {
                          lanes = [
                            {
                              name = "all";
                              subflakeInputs."./infra" = [ "nixpkgs" ];
                              inputs = [ "nixpkgs-remote" "infra" "addon" ];
                              commitTitle = "chore: update";
                            }
                          ];
                          manualInputs = [ "disko" "nixpkgs" ];
                          subflakeManualInputs."./infra" = [ "oranc" ];
                        }
                        """
                    ),
                    "cannot include input 'nixpkgs' in root flake: 'nixpkgs' follows 'infra/nixpkgs'",
                ),
                (
                    "ignore_only_not_in_lane_inputs",
                    mk_expr(
                        """
                        {
                          lanes = [
                            {
                              name = "remote";
                              inputs = [ "nixpkgs-remote" ];
                              ignoreOnlyInputs = [ "addon" ];
                              commitTitle = "chore: update remote";
                            }
                            {
                              name = "base";
                              subflakeInputs."./infra" = [ "nixpkgs" ];
                              inputs = [ "infra" "addon" ];
                              commitTitle = "chore: update base";
                            }
                          ];
                          manualInputs = [ "disko" ];
                          subflakeManualInputs."./infra" = [ "oranc" ];
                        }
                        """
                    ),
                    "lane 'remote' ignoreOnlyInputs includes 'addon', which is not in lane 'remote' inputs",
                ),
                (
                    "undeclared_subflake",
                    mk_expr(
                        """
                        {
                          lanes = [
                            {
                              name = "all";
                              subflakeInputs."./infra" = [ "nixpkgs" ];
                              subflakeInputs."./other" = [ "foo" ];
                              inputs = [ "nixpkgs-remote" "infra" "addon" ];
                              commitTitle = "chore: update";
                            }
                          ];
                          manualInputs = [ "disko" ];
                          subflakeManualInputs."./infra" = [ "oranc" ];
                        }
                        """
                    ),
                    "references undeclared subflake './other'",
                ),
                (
                    "lockfile_out_of_sync",
                    mk_expr(
                        """
                        {
                          lanes = [
                            {
                              name = "all";
                              subflakeInputs."./infra" = [ "nixpkgs" ];
                              inputs = [ "nixpkgs-remote" "infra" "addon" "extra-unlocked" ];
                              commitTitle = "chore: update";
                            }
                          ];
                          manualInputs = [ "disko" ];
                          subflakeManualInputs."./infra" = [ "oranc" ];
                        }
                        """,
                        extra_root_input="extra-unlocked = {};",
                    ),
                    "lockfile inputs in flake.lock do not match declared flake inputs",
                ),
                (
                    "unknown_default_scope",
                    mk_expr(
                        """
                        {
                          lanes = [
                            {
                              name = "all";
                              subflakeInputs."./infra" = [ "nixpkgs" ];
                              inputs = [ "nixpkgs-remote" "infra" "addon" ];
                              commitTitle = "chore: update";
                            }
                          ];
                          manualInputs = [ "disko" ];
                          subflakeManualInputs."./infra" = [ "oranc" ];
                        }
                        """,
                        default_scope_nix='"nonexistent"',
                    ),
                    "defaultScope 'nonexistent' is not one of the declared scopes",
                ),
                (
                    "unknown_scope_attribute",
                    mk_expr(
                        """
                        {
                          lanes = [
                            {
                              name = "all";
                              subflakeInputs."./infra" = [ "nixpkgs" ];
                              inputs = [ "nixpkgs-remote" "infra" "addon" ];
                              commitTitle = "chore: update";
                            }
                          ];
                          manualInputs = [ "disko" ];
                          subflakeManualInputs."./infra" = [ "oranc" ];
                        }
                        """,
                        scope_body_nix="build = {}; bogusScopeAttr = true;",
                    ),
                    "unknown attributes in scopes.default: [bogusScopeAttr]",
                ),
                (
                    "missing_scope_build_attribute",
                    mk_expr(
                        """
                        {
                          lanes = [
                            {
                              name = "all";
                              subflakeInputs."./infra" = [ "nixpkgs" ];
                              inputs = [ "nixpkgs-remote" "infra" "addon" ];
                              commitTitle = "chore: update";
                            }
                          ];
                          manualInputs = [ "disko" ];
                          subflakeManualInputs."./infra" = [ "oranc" ];
                        }
                        """,
                        scope_body_nix='description = "missing build";',
                    ),
                    "scopes.default must define 'build'",
                ),
                (
                    "unknown_vm_group_attribute",
                    mk_expr(
                        """
                        {
                          lanes = [
                            {
                              name = "all";
                              subflakeInputs."./infra" = [ "nixpkgs" ];
                              inputs = [ "nixpkgs-remote" "infra" "addon" ];
                              commitTitle = "chore: update";
                            }
                          ];
                          manualInputs = [ "disko" ];
                          subflakeManualInputs."./infra" = [ "oranc" ];
                        }
                        """,
                        scope_body_nix='build = {}; vmGroups = [ { name = "vm-a"; checks = {}; bogusVmKey = 1; } ];',
                    ),
                    "unknown attributes in scopes.default.vmGroups entry 'vm-a': [bogusVmKey]",
                ),
                (
                    "empty_explicit_allowed_lockfiles",
                    mk_expr(
                        """
                        {
                          lanes = [
                            {
                              name = "all";
                              subflakeInputs."./infra" = [ "nixpkgs" ];
                              inputs = [ "nixpkgs-remote" "infra" "addon" ];
                              allowedLockfiles = [];
                              commitTitle = "chore: update";
                            }
                          ];
                          manualInputs = [ "disko" ];
                          subflakeManualInputs."./infra" = [ "oranc" ];
                        }
                        """,
                    ),
                    "lane 'all' allowedLockfiles must be a non-empty list",
                ),
            ]
            for label, expr, expected_error in invalid_cases:
                with self.subTest(case=label):
                    res = eval_nix_expr(expr)
                    self.assertNotEqual(res.returncode, 0, f"Expected {label} to fail evaluation")
                    self.assertIn(expected_error, res.stderr)

    def test_explain_contract_on_real_nixos_config(self):
        human = subprocess.run(
            [*NIX_CI, "explain", "--project-dir", str(ROOT)],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        for snippet in (
            "Scopes (default: laptop):",
            "laptop [default] (x86_64-linux)",
            "remote (x86_64-linux)",
            "1. remote (verification scope: remote)",
            "2. laptop-addons (verification scope: laptop)",
            "3. laptop-base (verification scope: laptop)",
            "$ nix flake update --refresh nixpkgs --flake ./infra",
            "$ nix flake update --refresh infra home-manager nixos-hardware",
            "ignoreOnlyInputs: sing-box-geosite, sing-box-geoip",
            "nixpkgs -> infra/nixpkgs",
            "root (.): disko, impermanence, lanzaboote, sops-nix",
            "./infra: treefmt-nix, oranc",
            "Update Decision Rules:",
        ):
            self.assertIn(snippet, human)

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
        self.assertEqual(meta["defaultScope"], "laptop")
        self.assertEqual(
            meta["update"]["laneOrder"],
            ["remote", "laptop-addons", "laptop-base"],
        )
        self.assertEqual(
            meta["update"]["followedInputs"],
            [{"name": "nixpkgs", "follows": "infra/nixpkgs"}],
        )
        self.assertEqual(meta["update"]["rootLockfile"], "flake.lock")

        # Verify tracked Git subdirectory flake_ref_for uses git+file://...?dir=...
        sys.path.insert(0, str(ROOT / "infra/ci"))
        import evaluate as eval_mod

        self.assertEqual(
            eval_mod.flake_ref_for(ROOT / "infra"),
            f"git+file://{ROOT.resolve()}?dir=infra",
        )
        with tempfile.TemporaryDirectory() as untracked_tmp:
            untracked_dir = Path(untracked_tmp).resolve()
            (untracked_dir / "flake.nix").write_text("{ outputs = _: {}; }\n", encoding="utf-8")
            self.assertEqual(eval_mod.flake_ref_for(untracked_dir), f"path:{untracked_dir}")

            # Verify nix-cache.sh emits a clear error when outputs.lib.ci.cacheConfig is null.
            (untracked_dir / "infra/nix").mkdir(parents=True)
            (untracked_dir / "infra/nix/ci.nix").write_bytes((ROOT / "infra/nix/ci.nix").read_bytes())
            (untracked_dir / "flake.nix").write_text(
                "{\n"
                "  outputs = inputs@{ self }: {\n"
                "    lib.ci = (import ./infra/nix/ci.nix).mkProject {\n"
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

    def test_rule_snapshots_travel_with_other_updates(self):
        names = ("sing-box-geosite", "sing-box-geoip", "arkenfox-userjs")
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
                        "original": {"type": "github", "owner": "fixture", "repo": name},
                    }
                    for name in names
                },
            },
        }
        flake_nix = (
            "{\n"
            '  inputs.sing-box-geosite = { url = "github:fixture/sing-box-geosite"; flake = false; };\n'
            '  inputs.sing-box-geoip = { url = "github:fixture/sing-box-geoip"; flake = false; };\n'
            '  inputs.arkenfox-userjs = { url = "github:fixture/arkenfox-userjs"; flake = false; };\n'
            "  outputs = inputs@{ self, ... }:\n"
            "    let\n"
            "      ciLib = import ./infra/nix/ci.nix;\n"
            "    in {\n"
            "      lib.ci = ciLib.mkProject {\n"
            "        flake = self;\n"
            "        inherit inputs;\n"
            '        defaultScope = "laptop";\n'
            "        scopes = {\n"
            "          laptop.build = {};\n"
            "          remote.build = {};\n"
            "        };\n"
            "        update = {\n"
            "          lanes = [\n"
            "            {\n"
            '              name = "laptop-addons";\n'
            '              scope = "laptop";\n'
            '              inputs = [ "arkenfox-userjs" "sing-box-geosite" "sing-box-geoip" ];\n'
            '              ignoreOnlyInputs = [ "sing-box-geosite" "sing-box-geoip" ];\n'
            '              commitTitle = "chore: update laptop addon flake inputs";\n'
            "            }\n"
            "          ];\n"
            "        };\n"
            "      };\n"
            "    };\n"
            "}\n"
        )

        for scenario in ("unchanged", "rules", "mixed", "source"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)

                def git(*arguments, root=root):
                    return subprocess.check_output(["git", *arguments], cwd=root, text=True).strip()

                git("init", "--quiet", "--initial-branch=master")
                git("config", "user.name", "Update fixture")
                git("config", "user.email", "fixture@example.invalid")
                git("config", "commit.gpgsign", "false")
                (root / "infra/nix").mkdir(parents=True)
                (root / "infra/nix/ci.nix").write_bytes((ROOT / "infra/nix/ci.nix").read_bytes())
                (root / "flake.nix").write_text(flake_nix, encoding="utf-8")
                lock = root / "flake.lock"
                lock.write_text(json.dumps(baseline), encoding="utf-8")
                git("add", "--", "flake.nix", "flake.lock", "infra/nix/ci.nix")
                git("commit", "--quiet", "-m", "fixture")
                base = git("rev-parse", "HEAD")

                candidate = copy.deepcopy(baseline)
                if scenario != "unchanged":
                    for name in names if scenario == "mixed" else names[:2]:
                        candidate["nodes"][name]["locked"].update(
                            rev="1" * 40,
                            narHash="sha256-BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB=",
                            lastModified=2,
                        )
                if scenario == "source":
                    candidate["nodes"][names[0]]["locked"]["repo"] = "different-source"
                lock.write_text(json.dumps(candidate), encoding="utf-8")

                state, output = root / "candidate", root / "output"
                subprocess.run(
                    [
                        *NIX_CI,
                        "update",
                        "prepare",
                        "--project-dir",
                        str(root),
                        "--lane",
                        "laptop-addons",
                        "--state",
                        str(state),
                    ],
                    cwd=root,
                    env=os.environ
                    | {
                        "GITHUB_OUTPUT": str(output),
                        "GITHUB_RUN_ID": "1",
                        "GITHUB_RUN_ATTEMPT": "1",
                    },
                    check=True,
                    capture_output=True,
                    text=True,
                )
                values = dict(line.split("=", 1) for line in output.read_text().splitlines())
                if scenario in {"mixed", "source"}:
                    self.assertEqual(values["changed"], "true")
                    self.assertEqual(values["lane"], "laptop-addons")
                    self.assertEqual(values["scope"], "laptop")
                    self.assertEqual(values["sha"], git("rev-parse", "HEAD"))
                    self.assertEqual(json.loads(git("show", "HEAD:flake.lock")), candidate)
                    rec = json.loads((state / "update.json").read_text())
                    self.assertEqual(rec["base"], base)
                    self.assertEqual(rec["lane"], "laptop-addons")
                    self.assertEqual(rec["scope"], "laptop")
                else:
                    self.assertEqual(
                        values,
                        {"changed": "false", "lane": "laptop-addons", "scope": "laptop"},
                    )
                    self.assertEqual(git("rev-parse", "HEAD"), base)
                    self.assertFalse(state.exists())

    def test_multi_lane_independent_updates_and_dynamic_branch_merge(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            (
                up_base,
                up_remote,
                up_addon,
                up_rules,
                up_manual,
                origin_bare,
                project,
            ) = (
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

            def git(directory, *arguments):
                return subprocess.check_output(["git", *arguments], cwd=directory, text=True).strip()

            def commit(directory, message):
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

            def locked_rev(lock_path, name):
                lock = json.loads(lock_path.read_text(encoding="utf-8"))
                target = lock["nodes"][lock["root"]]["inputs"][name]
                if isinstance(target, list):
                    node = lock["root"]
                    for part in target:
                        node = lock["nodes"][node]["inputs"][part]
                    return lock["nodes"][node]["locked"]["rev"]
                return lock["nodes"][target]["locked"]["rev"]

            upstreams = (up_base, up_remote, up_addon, up_rules, up_manual)
            revs_v1 = {}
            for repo in upstreams:
                repo.mkdir()
                git(repo, "init", "--quiet", "--initial-branch=main")
                (repo / "flake.nix").write_text("{ outputs = { self }: { lib.v = 1; }; }\n")
                git(repo, "add", "--", "flake.nix")
                commit(repo, "v1")
                revs_v1[repo.name] = git(repo, "rev-parse", "HEAD")

            # Bare origin repository uses 'main' (NOT 'master') to test dynamic target branch resolution.
            origin_bare.mkdir()
            git(origin_bare, "init", "--bare", "--quiet", "--initial-branch=main")

            project.mkdir()
            git(project, "init", "--quiet", "--initial-branch=main")
            git(project, "remote", "add", "origin", str(origin_bare))
            (project / "infra").mkdir()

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
                "    let\n"
                "      inherit (inputs.infra.lib.ci) mkProject;\n"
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
                "        scopes = {\n"
                "          laptop.build = {};\n"
                "          remote.build = {};\n"
                "        };\n"
                "        update = {\n"
                "          lanes = [\n"
                "            {\n"
                '              name = "remote";\n'
                '              scope = "remote";\n'
                '              inputs = [ "nixpkgs-remote" ];\n'
                '              commitTitle = "chore: update remote flake inputs";\n'
                "            }\n"
                "            {\n"
                '              name = "laptop-addons";\n'
                '              scope = "laptop";\n'
                '              inputs = [ "arkenfox-userjs" "sing-box-geosite" ];\n'
                '              ignoreOnlyInputs = [ "sing-box-geosite" ];\n'
                '              commitTitle = "chore: update laptop addon flake inputs";\n'
                "            }\n"
                "            {\n"
                '              name = "laptop-base";\n'
                '              scope = "laptop";\n'
                '              subflakeInputs."./infra" = [ "nixpkgs" ];\n'
                '              inputs = [ "infra" ];\n'
                '              commitTitle = "chore: update laptop base flake inputs";\n'
                "            }\n"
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
            subprocess.run(
                ["nix", "flake", "lock", "./infra"],
                cwd=project,
                check=True,
                capture_output=True,
                text=True,
            )
            git(project, "add", "-N", "--", "infra/flake.lock")
            subprocess.run(
                ["nix", "flake", "lock"],
                cwd=project,
                check=True,
                capture_output=True,
                text=True,
            )
            git(project, "add", "--", "infra/flake.lock", "flake.lock")
            commit(project, "initial multi-lane baseline")
            git(project, "push", "--quiet", "origin", "HEAD:refs/heads/main")

            # Multiple lanes require explicit --lane and reject unknown lane names.
            missing_lane = subprocess.run(
                [*NIX_CI, "update", "prepare", "--project-dir", str(project), "--state", str(work / "no-lane")],
                cwd=project,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(missing_lane.returncode, 0)
            self.assertIn("--lane is required", missing_lane.stderr)

            unknown_lane = subprocess.run(
                [
                    *NIX_CI,
                    "update",
                    "prepare",
                    "--project-dir",
                    str(project),
                    "--lane",
                    "bogus",
                    "--state",
                    str(work / "bad-lane"),
                ],
                cwd=project,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(unknown_lane.returncode, 0)
            self.assertIn("Unknown update lane 'bogus'", unknown_lane.stderr)

            # First advance ONLY rules + manual + base + remote (leaving addon at v1) to verify
            # laptop-addons skips candidate when only ignoreOnlyInputs changed!
            revs_v2 = {}
            for repo in (up_base, up_remote, up_rules, up_manual):
                (repo / "flake.nix").write_text("{ outputs = { self }: { lib.v = 2; }; }\n")
                git(repo, "add", "--", "flake.nix")
                commit(repo, "v2")
                revs_v2[repo.name] = git(repo, "rev-parse", "HEAD")

            # Dirty working tree (even on flake.lock or untracked files) is rejected BEFORE --update-locks runs,
            # and unrelated modified files outside allowedLockfiles are rejected without --update-locks.
            (project / "README.md").write_text("unrelated\n", encoding="utf-8")
            dirty_update_locks = subprocess.run(
                [
                    *NIX_CI,
                    "update",
                    "prepare",
                    "--update-locks",
                    "--project-dir",
                    str(project),
                    "--lane",
                    "remote",
                    "--state",
                    str(work / "dirty-before-update-locks"),
                ],
                cwd=project,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(dirty_update_locks.returncode, 0)
            self.assertIn("Working tree must be clean before running --update-locks", dirty_update_locks.stderr)

            rejected = subprocess.run(
                [
                    *NIX_CI,
                    "update",
                    "prepare",
                    "--project-dir",
                    str(project),
                    "--lane",
                    "remote",
                    "--state",
                    str(work / "rejected"),
                ],
                cwd=project,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(rejected.returncode, 0)
            (project / "README.md").unlink()

            # Build fake `gh` CLI backed by origin_bare with default_branch="main".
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
                "    method = 'GET'\n"
                "    fields = {}\n"
                "    endpoint = None\n"
                "    jq_expr = None\n"
                "    i = 1\n"
                "    while i < len(args):\n"
                "        a = args[i]\n"
                "        if a == '--method': method = args[i + 1]; i += 2\n"
                "        elif a in ('-f', '-F'): k, v = args[i + 1].split('=', 1); fields[k] = v; i += 2\n"
                "        elif a == '--jq': jq_expr = args[i + 1]; i += 2\n"
                "        else: endpoint = a; i += 1\n"
                "    if method == 'GET' and jq_expr == '.default_branch':\n"
                "        print(data['default_branch']); raise SystemExit(0)\n"
                "    if method == 'GET' and '/git/ref/heads/' in endpoint:\n"
                "        branch = endpoint.split('/git/ref/heads/', 1)[1]\n"
                "        print(git_bare('rev-parse', f'refs/heads/{branch}')); raise SystemExit(0)\n"
                "    if method == 'PATCH' and '/git/refs/heads/' in endpoint:\n"
                "        branch = endpoint.split('/git/refs/heads/', 1)[1]\n"
                "        sha = fields['sha']\n"
                "        cur = git_bare('rev-parse', f'refs/heads/{branch}')\n"
                "        anc = subprocess.run(['git', f'--git-dir={ORIGIN}', 'merge-base', '--is-ancestor', cur, sha])\n"
                "        if fields.get('force') == 'false' and anc.returncode != 0:\n"
                "            raise SystemExit(1)\n"
                "        git_bare('update-ref', f'refs/heads/{branch}', sha, cur)\n"
                "        for pr in data['prs']:\n"
                "            if pr['base'] == branch and pr['state'] == 'OPEN':\n"
                "                pr['state'] = 'MERGED'\n"
                "        STATE.write_text(json.dumps(data))\n"
                "        print(json.dumps({'object': {'sha': sha}})); raise SystemExit(0)\n"
                "    if method == 'DELETE' and '/git/refs/heads/' in endpoint:\n"
                "        branch = endpoint.split('/git/refs/heads/', 1)[1]\n"
                "        subprocess.run(['git', f'--git-dir={ORIGIN}', 'update-ref', '-d', f'refs/heads/{branch}'], check=False)\n"
                "        raise SystemExit(0)\n"
                "elif args[:2] == ['pr', 'list']:\n"
                "    head = args[args.index('--head') + 1]\n"
                "    matches = [p['url'] for p in data['prs'] if p['head'] == head]\n"
                "    print(matches[0] if matches else ''); raise SystemExit(0)\n"
                "elif args[:2] == ['pr', 'create']:\n"
                "    base = args[args.index('--base') + 1]\n"
                "    head = args[args.index('--head') + 1]\n"
                "    url = f'https://github.example/owner/repo/pull/{len(data[\"prs\"]) + 1}'\n"
                "    data['prs'].append({'url': url, 'base': base, 'head': head, 'state': 'OPEN'})\n"
                "    STATE.write_text(json.dumps(data))\n"
                "    print(url); raise SystemExit(0)\n"
                "elif args[:2] == ['pr', 'view']:\n"
                "    url = args[2]\n"
                "    pr = next(p for p in data['prs'] if p['url'] == url)\n"
                "    print(pr['state']); raise SystemExit(0)\n"
                "elif args[:2] == ['pr', 'close']:\n"
                "    url = args[2]\n"
                "    for p in data['prs']:\n"
                "        if p['url'] == url: p['state'] = 'CLOSED'\n"
                "    STATE.write_text(json.dumps(data)); raise SystemExit(0)\n"
                "raise SystemExit(f'Unhandled gh invocation: {args}')\n",
                encoding="utf-8",
            )
            fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IEXEC)

            base_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("NIX_CI_DEFAULT_BRANCH", "GITHUB_REF_NAME")
            }
            base_env["PATH"] = f"{fake_bin}:{base_env.get('PATH', '')}"
            base_env["GITHUB_REPOSITORY"] = "owner/repo"
            base_env["GITHUB_RUN_ID"] = "42"
            base_env["GITHUB_RUN_ATTEMPT"] = "1"

            def run_prepare(checkout, lane, tag):
                st = work / f"state-{lane}-{tag}"
                out = work / f"out-{lane}-{tag}"
                subprocess.run(
                    [
                        *NIX_CI,
                        "update",
                        "prepare",
                        "--update-locks",
                        "--project-dir",
                        str(checkout),
                        "--lane",
                        lane,
                        "--state",
                        str(st),
                    ],
                    cwd=checkout,
                    env=base_env | {"GITHUB_OUTPUT": str(out)},
                    check=True,
                    capture_output=True,
                    text=True,
                )
                outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
                rec = json.loads((st / "update.json").read_text()) if (st / "update.json").exists() else None
                return st, rec, outputs

            # Lane 1: remote updates ONLY nixpkgs-remote in flake.lock and merges dynamically into 'main'.
            st_remote, rec_remote, out_remote = run_prepare(project, "remote", "1")
            self.assertEqual(out_remote["changed"], "true")
            self.assertEqual(out_remote["scope"], "remote")
            self.assertEqual(rec_remote["lockfiles"], ["flake.lock"])
            self.assertEqual(locked_rev(project / "flake.lock", "nixpkgs-remote"), revs_v2["up-remote"])
            self.assertEqual(locked_rev(project / "infra/flake.lock", "nixpkgs"), revs_v1["up-base"])
            self.assertEqual(locked_rev(project / "flake.lock", "disko"), revs_v1["up-manual"])

            merge_out_1 = work / "merge-out-1"
            merge_sum_1 = work / "merge-sum-1.md"
            subprocess.run(
                [*NIX_CI, "update", "merge", "--project-dir", str(project), "--state", str(st_remote)],
                cwd=project,
                env=base_env
                | {
                    "GITHUB_OUTPUT": str(merge_out_1),
                    "GITHUB_STEP_SUMMARY": str(merge_sum_1),
                },
                check=True,
                capture_output=True,
                text=True,
            )
            m1_vals = dict(line.split("=", 1) for line in merge_out_1.read_text().splitlines())
            self.assertEqual(m1_vals["merged"], "true")
            self.assertEqual(m1_vals["target_branch"], "main")
            self.assertEqual(m1_vals["sha"], rec_remote["head"])
            self.assertEqual(
                subprocess.check_output(
                    ["git", f"--git-dir={origin_bare}", "rev-parse", "refs/heads/main"],
                    text=True,
                ).strip(),
                rec_remote["head"],
            )
            self.assertIn("Merged revision into `main`", merge_sum_1.read_text())

            # Lane 2a: laptop-addons when ONLY sing-box-geosite (ignoreOnlyInputs) changed -> ignored,
            # AND working tree is rolled back clean so subsequent lanes can run in the SAME checkout!
            checkout_2a = work / "checkout-2a"
            git(work, "clone", "--quiet", "--branch", "main", str(origin_bare), str(checkout_2a))
            _st_2a, rec_2a, out_2a = run_prepare(checkout_2a, "laptop-addons", "rules-only")
            self.assertEqual(out_2a["changed"], "false")
            self.assertIsNone(rec_2a)
            self.assertEqual(
                git(checkout_2a, "status", "--porcelain"),
                "",
                "Ignored --update-locks must restore clean working tree",
            )

            # Lane 2b: advance arkenfox-userjs to v2 -> laptop-addons commits BOTH addon and rules
            # directly in checkout_2a (verifying sequential execution in the same checkout)!
            (up_addon / "flake.nix").write_text("{ outputs = { self }: { lib.v = 2; }; }\n")
            git(up_addon, "add", "--", "flake.nix")
            commit(up_addon, "v2")
            revs_v2["up-addon"] = git(up_addon, "rev-parse", "HEAD")

            checkout_2b = checkout_2a
            st_2b, rec_2b, out_2b = run_prepare(checkout_2b, "laptop-addons", "mixed")
            self.assertEqual(out_2b["changed"], "true")
            self.assertEqual(out_2b["scope"], "laptop")
            self.assertEqual(rec_2b["lockfiles"], ["flake.lock"])
            self.assertEqual(locked_rev(checkout_2b / "flake.lock", "arkenfox-userjs"), revs_v2["up-addon"])
            self.assertEqual(locked_rev(checkout_2b / "flake.lock", "sing-box-geosite"), revs_v2["up-rules"])
            self.assertEqual(locked_rev(checkout_2b / "infra/flake.lock", "nixpkgs"), revs_v1["up-base"])
            subprocess.run(
                [*NIX_CI, "update", "merge", "--project-dir", str(checkout_2b), "--state", str(st_2b)],
                cwd=checkout_2b,
                env=base_env,
                check=True,
                capture_output=True,
                text=True,
            )

            # Lane 3: laptop-base updates BOTH infra/flake.lock and flake.lock while manual inputs stay pinned!
            checkout_3 = work / "checkout-3"
            git(work, "clone", "--quiet", "--branch", "main", str(origin_bare), str(checkout_3))
            st_3, rec_3, out_3 = run_prepare(checkout_3, "laptop-base", "base")
            self.assertEqual(out_3["changed"], "true")
            self.assertEqual(out_3["scope"], "laptop")
            self.assertEqual(rec_3["base"], rec_2b["head"])
            self.assertEqual(sorted(rec_3["lockfiles"]), ["flake.lock", "infra/flake.lock"])
            self.assertEqual(locked_rev(checkout_3 / "infra/flake.lock", "nixpkgs"), revs_v2["up-base"])
            self.assertEqual(locked_rev(checkout_3 / "flake.lock", "nixpkgs"), revs_v2["up-base"])
            self.assertEqual(locked_rev(checkout_3 / "flake.lock", "disko"), revs_v1["up-manual"])
            self.assertEqual(locked_rev(checkout_3 / "infra/flake.lock", "oranc"), revs_v1["up-manual"])

            # Simulate remote target branch ('main') advancing concurrently while laptop-base was verifying!
            # `nix-ci update merge` MUST fail with non-zero exit, merged=false, and Step Summary conflict explanation!
            concurrent_checkout = work / "concurrent-writer"
            git(work, "clone", "--quiet", "--branch", "main", str(origin_bare), str(concurrent_checkout))
            (concurrent_checkout / "NOTES.md").write_text("concurrent commit on main\n", encoding="utf-8")
            git(concurrent_checkout, "add", "--", "NOTES.md")
            commit(concurrent_checkout, "concurrent main advance")
            concurrent_sha = git(concurrent_checkout, "rev-parse", "HEAD")
            git(concurrent_checkout, "push", "--quiet", "origin", "HEAD:refs/heads/main")

            stale_out = work / "stale-merge-output"
            stale_summary = work / "stale-merge-summary.md"
            stale_merge = subprocess.run(
                [*NIX_CI, "update", "merge", "--project-dir", str(checkout_3), "--state", str(st_3)],
                cwd=checkout_3,
                env=base_env
                | {
                    "GITHUB_OUTPUT": str(stale_out),
                    "GITHUB_STEP_SUMMARY": str(stale_summary),
                },
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(
                stale_merge.returncode,
                0,
                "Expected stale target branch merge to fail with non-zero exit status",
            )
            stale_vals = dict(line.split("=", 1) for line in stale_out.read_text().splitlines())
            self.assertEqual(stale_vals["merged"], "false")
            self.assertEqual(stale_vals["sha"], rec_3["head"])
            self.assertEqual(stale_vals["remote_head"], concurrent_sha)
            self.assertEqual(stale_vals["target_branch"], "main")
            summary_text = stale_summary.read_text()
            self.assertIn("laptop-base", summary_text)
            self.assertIn("`main`", summary_text)
            self.assertIn(concurrent_sha, summary_text)
            self.assertEqual(
                subprocess.check_output(
                    ["git", f"--git-dir={origin_bare}", "rev-parse", "refs/heads/main"],
                    text=True,
                ).strip(),
                concurrent_sha,
            )

    def test_distributed_bundle_handoff_and_runner_finalize(self):
        runner_sh = str(ROOT / "infra/ci/runner.sh")
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            origin_bare = work / "origin.git"
            stage1_repo = work / "stage1-repo"

            def git(directory, *arguments):
                return subprocess.check_output(["git", *arguments], cwd=directory, text=True).strip()

            origin_bare.mkdir()
            git(origin_bare, "init", "--bare", "--quiet", "--initial-branch=main")

            stage1_repo.mkdir()
            git(stage1_repo, "init", "--quiet", "--initial-branch=main")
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
                "    let ciLib = import ./infra/nix/ci.nix;\n"
                "    in {\n"
                "      lib.ci = ciLib.mkProject {\n"
                "        flake = self;\n"
                "        inherit inputs;\n"
                "        scopes.default.build = {};\n"
                "        update.lanes = [{\n"
                '          name = "addons";\n'
                '          inputs = [ "addon" ];\n'
                '          commitTitle = "chore: update addon";\n'
                "        }];\n"
                "      };\n"
                "    };\n"
                "}\n",
                encoding="utf-8",
            )
            (stage1_repo / "flake.lock").write_text(json.dumps(baseline_lock), encoding="utf-8")
            git(stage1_repo, "add", "--", "flake.nix", "flake.lock", "infra/nix/ci.nix")
            git(
                stage1_repo,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--no-gpg-sign",
                "--quiet",
                "-m",
                "baseline",
            )
            base_sha = git(stage1_repo, "rev-parse", "HEAD")
            git(stage1_repo, "push", "--quiet", "origin", "HEAD:refs/heads/main")

            updated_lock = copy.deepcopy(baseline_lock)
            updated_lock["nodes"]["addon"]["locked"]["rev"] = "b" * 40
            (stage1_repo / "flake.lock").write_text(json.dumps(updated_lock), encoding="utf-8")

            prep_state = work / "stage1-update"
            subprocess.run(
                [
                    *NIX_CI,
                    "update",
                    "prepare",
                    "--project-dir",
                    str(stage1_repo),
                    "--lane",
                    "addons",
                    "--state",
                    str(prep_state),
                ],
                cwd=stage1_repo,
                env=os.environ | {"GITHUB_RUN_ID": "99", "GITHUB_RUN_ATTEMPT": "2"},
                check=True,
                capture_output=True,
                text=True,
            )
            rec = json.loads((prep_state / "update.json").read_text(encoding="utf-8"))
            self.assertTrue((prep_state / "candidate.bundle").is_file())
            # Unverified candidate commit was NOT pushed to origin during Stage 1.
            self.assertEqual(
                subprocess.check_output(
                    ["git", f"--git-dir={origin_bare}", "rev-parse", "refs/heads/main"],
                    text=True,
                ).strip(),
                base_sha,
            )

            # Advance origin concurrently before Stage 3 clones origin, verifying candidate.bundle
            # still applies cleanly onto a fresher fetch-depth=0 checkout and lets merge detect staleness.
            writer = work / "writer"
            git(work, "clone", "--quiet", "--branch", "main", str(origin_bare), str(writer))
            (writer / "CONCURRENT.txt").write_text("race\n", encoding="utf-8")
            git(writer, "add", "--", "CONCURRENT.txt")
            git(
                writer,
                "-c",
                "user.name=Writer",
                "-c",
                "user.email=writer@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--no-gpg-sign",
                "--quiet",
                "-m",
                "concurrent commit",
            )
            concurrent_sha = git(writer, "rev-parse", "HEAD")
            git(writer, "push", "--quiet", "origin", "HEAD:refs/heads/main")

            stage3_repo = work / "stage3-repo"
            git(work, "clone", "--quiet", "--branch", "main", str(origin_bare), str(stage3_repo))
            self.assertEqual(git(stage3_repo, "rev-parse", "HEAD"), concurrent_sha)

            # Dirty working tree must be rejected by `update apply`.
            (stage3_repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
            dirty_apply = subprocess.run(
                [
                    *NIX_CI,
                    "update",
                    "apply",
                    "--project-dir",
                    str(stage3_repo),
                    "--state",
                    str(prep_state),
                ],
                cwd=stage3_repo,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(dirty_apply.returncode, 0)
            self.assertIn("Working tree must be clean", dirty_apply.stderr)
            (stage3_repo / "dirty.txt").unlink()

            # Corrupt bundle must preserve git bundle's stderr diagnostics instead of swallowing them.
            corrupt_state = work / "corrupt-update"
            corrupt_state.mkdir()
            (corrupt_state / "update.json").write_text(
                (prep_state / "update.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (corrupt_state / "candidate.bundle").write_text("not a git bundle\n", encoding="utf-8")
            corrupt_apply = subprocess.run(
                [
                    *NIX_CI,
                    "update",
                    "apply",
                    "--project-dir",
                    str(stage3_repo),
                    "--state",
                    str(corrupt_state),
                ],
                cwd=stage3_repo,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(corrupt_apply.returncode, 0)
            self.assertIn("git bundle verify failed", corrupt_apply.stderr)
            self.assertIn("bundle", corrupt_apply.stderr.lower())

            apply_out = work / "apply-output"
            subprocess.run(
                [
                    *NIX_CI,
                    "update",
                    "apply",
                    "--project-dir",
                    str(stage3_repo),
                    "--state",
                    str(prep_state),
                ],
                cwd=stage3_repo,
                env=os.environ | {"GITHUB_OUTPUT": str(apply_out)},
                check=True,
                capture_output=True,
                text=True,
            )
            apply_vals = dict(line.split("=", 1) for line in apply_out.read_text().splitlines())
            self.assertEqual(apply_vals["sha"], rec["head"])
            self.assertEqual(apply_vals["lane"], "addons")
            self.assertEqual(apply_vals["scope"], "default")
            self.assertEqual(git(stage3_repo, "rev-parse", "HEAD"), rec["head"])
            self.assertEqual(git(stage3_repo, "rev-parse", "HEAD^"), base_sha)
            self.assertFalse((stage3_repo / "CONCURRENT.txt").exists())

            # Exercise `runner.sh resolve-names`, `init --from-transfer`, and `finalize-report` host path.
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
            self.assertEqual(names_vals["transfer-artifact"], "transfer.diagnostics-update-addons.attempt-2")
            self.assertEqual(names_vals["timings-prefix"], "timings.diagnostics-update-addons.attempt-2")

            transfer_dir = work / "transfer"
            (transfer_dir / "delta").mkdir(parents=True)
            (transfer_dir / "delta/delta-manifest.json").write_text(
                json.dumps({"paths": [], "prerequisitePaths": [], "files": {}}),
                encoding="utf-8",
            )
            shutil.copytree(prep_state, transfer_dir / "update")
            manifest = {
                "groups": [
                    {
                        "name": "build",
                        "vm": None,
                        "entries": [
                            {
                                "name": "pkg-a",
                                "drv": "/nix/store/11111111111111111111111111111111-pkg-a.drv",
                                "outputs": ["/nix/store/11111111111111111111111111111111-pkg-a"],
                                "vm": False,
                            }
                        ],
                    },
                    {
                        "name": "vm-alpha",
                        "vm": "nixos",
                        "entries": [
                            {
                                "name": "vm-alpha",
                                "drv": "/nix/store/22222222222222222222222222222222-vm-alpha.drv",
                                "outputs": ["/nix/store/22222222222222222222222222222222-vm-alpha"],
                                "vm": True,
                            }
                        ],
                    },
                ]
            }
            (transfer_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            stage1_events = [
                {
                    "pass": "candidate",
                    "phase": "build",
                    "attempt": "att-build",
                    "kind": "build-start",
                    "started": "2026-12-07T00:00:00+00:00",
                    "log": "logs/candidate/build/att-build.log",
                },
                {
                    "pass": "candidate",
                    "phase": "build",
                    "attempt": "att-build",
                    "kind": "target",
                    "name": "pkg-a",
                    "drv": "/nix/store/11111111111111111111111111111111-pkg-a.drv",
                    "outputs": ["/nix/store/11111111111111111111111111111111-pkg-a"],
                    "vm": False,
                    "source": "executed",
                    "success": True,
                    "buildSeconds": 1.5,
                    "restoreSeconds": None,
                },
                {
                    "pass": "candidate",
                    "phase": "build",
                    "attempt": "att-build",
                    "kind": "build",
                    "started": "2026-12-07T00:00:00+00:00",
                    "seconds": 1.5,
                    "returncode": 0,
                    "command": ["nix", "build"],
                    "log": "logs/candidate/build/att-build.log",
                },
            ]
            (transfer_dir / "timings.jsonl").write_text(
                "".join(json.dumps(e) + "\n" for e in stage1_events),
                encoding="utf-8",
            )

            runner_temp = work / "runner-temp"
            runner_temp.mkdir()
            gh_env_file = work / "gh-env"
            gh_out_file = work / "gh-out"
            step_summary = work / "step-summary.md"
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
                [
                    "bash",
                    runner_sh,
                    "init",
                    "--from-transfer",
                    str(transfer_dir),
                    "--stage",
                    "finalize",
                ],
                env=runner_base_env,
                check=True,
            )
            init_vals = dict(line.split("=", 1) for line in gh_out_file.read_text().splitlines())
            finalize_state = Path(init_vals["state-dir"])
            self.assertTrue((finalize_state / "delta/delta-manifest.json").is_file())
            self.assertTrue((finalize_state / "update/candidate.bundle").is_file())

            vm_timings_dir = work / "vm-timings"
            vm_timings_dir.mkdir()

            # Missing Stage 2 VM timings file must fail finalize-report before merge/release.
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

            stage2_events = [
                {
                    "pass": "candidate",
                    "phase": "vm-alpha",
                    "attempt": "att-vm-alpha",
                    "kind": "build-start",
                    "started": "2026-12-07T00:01:00+00:00",
                    "log": "logs/candidate/vm-alpha/att-vm-alpha.log",
                },
                {
                    "pass": "candidate",
                    "phase": "vm-alpha",
                    "attempt": "att-vm-alpha",
                    "kind": "target",
                    "name": "vm-alpha",
                    "drv": "/nix/store/22222222222222222222222222222222-vm-alpha.drv",
                    "outputs": ["/nix/store/22222222222222222222222222222222-vm-alpha"],
                    "vm": True,
                    "source": "executed",
                    "success": True,
                    "buildSeconds": 12.0,
                    "restoreSeconds": None,
                },
                {
                    "pass": "candidate",
                    "phase": "vm-alpha",
                    "attempt": "att-vm-alpha",
                    "kind": "build",
                    "started": "2026-12-07T00:01:00+00:00",
                    "seconds": 12.0,
                    "returncode": 0,
                    "command": ["nix", "build"],
                    "log": "logs/candidate/vm-alpha/att-vm-alpha.log",
                },
            ]
            (vm_timings_dir / "timings-vm-alpha.jsonl").write_text(
                "".join(json.dumps(e) + "\n" for e in stage2_events),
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
            rendered = step_summary.read_text(encoding="utf-8")
            self.assertIn("## Nix build and VM results", rendered)
            self.assertIn("| candidate | vm-alpha | executed | success |", rendered)
            self.assertIn("1/1 freshly executed (all required VM tests freshly executed)", rendered)


if __name__ == "__main__":
    unittest.main()
