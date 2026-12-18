{
  inputs,
  pkgs,
  system,
  upgradeWarnings ? rec {
    backup = {
      stop = "Stopping an interrupted backup took at least 30 seconds";
      shutdown = "Shutdown during backup exceeded 60 seconds";
      delivery = "Backup notification text differs";
      notification_quota = "Notification container resource or log limits differ";
    };
    network-local = {
      inherit (backup) notification_quota;
      notification_recovery = "Bark delivery did not recover after a network or Docker transition";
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
