{
  pkgs,
  job,
  warnings,
}:
build:
let
  variant =
    upgrade:
    let
      module =
        if upgrade then
          pkgs.writeText "upgrade.py" ''
            ${builtins.readFile ./upgrade.py}
            checks = Checks(${builtins.toJSON job}, ${builtins.toJSON warnings})
          ''
        else
          ./upgrade.py;
    in
    build {
      inherit module upgrade;
      setup = ''
        chmod u+w tests
        cp ${module} tests/upgrade.py
        ${pkgs.lib.optionalString upgrade ''mkdir -p "$out"''}
      '';
      finish =
        steps:
        pkgs.lib.optionalString upgrade ''
          python3 -c 'import sys; from tests.upgrade import checks; checks.write(sys.argv[1], ${builtins.toJSON steps})' "$out"
        '';
    };
in
variant false
// {
  upgrade = variant true // {
    upgradeWarnings = builtins.attrValues warnings;
  };
}
