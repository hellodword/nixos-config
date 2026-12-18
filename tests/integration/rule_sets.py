#!/usr/bin/env python3
"""Integration entry point for remote rule-set availability and native compilation checks."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

from tests.integration import finish_precheck, precheck
from tests.support import ROOT, load_script

checker = load_script("network/check_rule_sets.py")


def build_tools(nixpkgs_input):
    expr = f"""
    let
      flake = builtins.getFlake ("git+file://" + toString {json.dumps(str(ROOT))});
      pkgs = flake.inputs.{nixpkgs_input}.legacyPackages.x86_64-linux;
      regex = import {json.dumps(str(ROOT / "nix/route-regex.nix"))} {{ inherit pkgs; }};
    in
    pkgs.linkFarm "rule-set-check-tools" [
      {{ name = "curl"; path = "${{pkgs.curl}}/bin/curl"; }}
      {{ name = "sing-box"; path = "${{pkgs.sing-box}}/bin/sing-box"; }}
      {{ name = "route-regex"; path = "${{regex}}/bin/route-regex"; }}
    ]
    """
    out = subprocess.check_output(
        [
            "nix",
            "build",
            "--no-update-lock-file",
            "--impure",
            "--no-link",
            "--print-out-paths",
            "--expr",
            expr,
        ],
        cwd=ROOT,
        text=True,
    ).strip()
    root = Path(out)
    return str(root / "curl"), str(root / "sing-box"), str(root / "route-regex")


def verify_clients(sing_box, regex_tool):
    """Prove the clients accept a local rule independently of upstream content."""
    pattern = "^example[.]invalid$"
    source = json.dumps({"version": 3, "rules": [{"domain_regex": [pattern]}]}).encode()
    binary = checker.run_sing_box(sing_box, "compile", source)
    target = {"tag": "control", "format": "binary", "scopes": ["domain"]}
    decoded = checker.validate_sing_box(target, binary, sing_box=sing_box)
    compiled = subprocess.check_output([regex_tool], input=json.dumps(decoded), text=True, timeout=30)
    if decoded != [pattern] or not json.loads(compiled).get(pattern):
        raise RuntimeError("Local rule round trip failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nixpkgs-input", default="nixpkgs")
    parser.add_argument("--catalog", type=Path, default=ROOT / "data/network/purposes.toml")
    parser.add_argument("--curl")
    parser.add_argument("--sing-box")
    parser.add_argument("--regex-tool")
    args = parser.parse_args()

    curl, sing_box, regex_tool = args.curl, args.sing_box, args.regex_tool
    if not (curl and sing_box and regex_tool):
        built_curl, built_sing_box, built_regex = build_tools(args.nixpkgs_input)
        curl = curl or built_curl
        sing_box = sing_box or built_sing_box
        regex_tool = regex_tool or built_regex

    checks = precheck("rule_sets")
    if checks.warnings is not None:
        verify_clients(sing_box, regex_tool)
    result = checker.check_catalog(
        args.catalog,
        curl=curl,
        sing_box=sing_box,
        regex_tool=regex_tool,
    )
    if checks.warnings is not None:
        if not result["checked_targets"]:
            raise RuntimeError("No online rule sets declared")
        for item in result["failures"]:
            checks.expect(False, item["kind"])
            print(f"Rule source {item['tag']} ({item['client']}): {item['kind']} failure", file=sys.stderr)
        finish_precheck(checks)
        return 0
    checker.write_step_summary(result)
    if result["failures"]:
        for item in result["failures"]:
            print(
                f"FAIL [{item['tag']}] ({item['client']}) {item['url']}: {item['error']}",
                file=sys.stderr,
            )
        return 1
    print(
        json.dumps(
            {
                "result": "passed",
                "nixpkgsInput": args.nixpkgs_input,
                "checkedTargets": result["checked_targets"],
                "uniqueUrls": result["unique_urls"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
