{
  inputs,
  pkgs,
  system,
  upgradeWarnings ? {
    backup = {
      stop = "Stopping an interrupted backup took at least 30 seconds";
      shutdown = "Shutdown during backup exceeded 60 seconds";
      delivery = "Backup notification text differs";
    };
  },
}:
let
  mkChecks =
    vmPkgs:
    map (
      scenario:
      let
        job = "vm-${scenario}";
        test = inputs.infra.lib.testing.mkTest vmPkgs (
          import (../tests/vm + "/${scenario}.nix") { inherit inputs; }
        );
        warnings = upgradeWarnings.${scenario} or { };
      in
      {
        name = job;
        value =
          if warnings == { } then
            test
          else
            import ../tests/upgrade.nix
              {
                pkgs = vmPkgs;
                inherit job warnings;
              }
              (
                mode:
                test.extend {
                  modules = [
                    {
                      testScript = vmPkgs.lib.mkBefore ''
                        from runpy import run_path
                        checks = run_path("${mode.module}")["checks"]
                      '';
                    }
                  ]
                  ++ vmPkgs.lib.optional mode.upgrade {
                    testScript = vmPkgs.lib.mkAfter "checks.write(driver.out_dir)";
                  };
                }
              );
      }
    );
in
{
  laptop = mkChecks pkgs [
    "network-local"
    "network-overlay"
    "boot-persist"
    "sway"
    "backup"
    "files"
  ];
  remote = mkChecks inputs.nixpkgs-remote.legacyPackages.${system} [ "vps" ];
}
