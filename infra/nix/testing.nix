# Reusable NixOS QEMU VM test constructor and shared runtime/GUI/CDP helpers.
let
  runtimePy = builtins.path {
    path = ../testing/runtime.py;
    name = "infra-testing-runtime.py";
  };
  guiPy = builtins.path {
    path = ../testing/gui.py;
    name = "infra-testing-gui.py";
  };
  testingDir = builtins.path {
    path = ../testing;
    name = "infra-testing-cdp";
    filter =
      path: type:
      type == "regular"
      && builtins.elem (baseNameOf path) [
        "runtime.py"
        "vscode_cdp.py"
      ];
  };

  mkTest =
    pkgs: testModule:
    pkgs.testers.runNixOSTest {
      imports = [ testModule ];
      qemu.forceAccel = pkgs.lib.mkDefault true;
    };
in
{
  inherit
    mkTest
    testingDir
    runtimePy
    guiPy
    ;
}
