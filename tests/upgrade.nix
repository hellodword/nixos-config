{
  pkgs,
  job,
  warnings,
}:
build:
let
  module = pkgs.writeText "upgrade.py" ''
    ${builtins.readFile ./upgrade.py}
    checks = Checks(${builtins.toJSON job}, ${builtins.toJSON warnings})
  '';
  rawCheck =
    build {
      inherit module;
      setup = ''
        chmod u+w tests
        cp ${module} tests/upgrade.py
        mkdir -p "$out"
      '';
      finish = steps: ''
        python3 -c 'import sys; from tests.upgrade import checks; checks.write(sys.argv[1], ${builtins.toJSON steps})' "$out"
      '';
    }
    // {
      upgradeWarnings = builtins.attrValues warnings;
    };
  strict = pkgs.runCommandLocal "${rawCheck.name}-strict" { } ''
    result=${rawCheck}/upgrade-result.json
    if ! ${pkgs.jq}/bin/jq -se --arg job ${pkgs.lib.escapeShellArg job} '
      . == [{version: 1, job: $job, mode: "upgrade", required: "passed", warnings: []}]
    ' "$result" >/dev/null; then
      echo "${job} failed strict verification" >&2
      cat "$result" >&2
      exit 1
    fi
    ln -s ${rawCheck} "$out"
  '';
in
rawCheck
// strict
// {
  inherit rawCheck;
  upgrade = rawCheck;
}
