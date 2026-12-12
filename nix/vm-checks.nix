{
  inputs,
  pkgs,
  system,
}:
let
  mkChecks =
    vmPkgs:
    map (scenario: {
      name = "vm-${scenario}";
      value = inputs.infra.lib.testing.mkTest vmPkgs (
        import (../tests/vm + "/${scenario}.nix") { inherit inputs; }
      );
    });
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
