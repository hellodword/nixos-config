{ pkgs }:
{
  package,
  name ? pkgs.lib.getName package,
  executable ? name,
  runtime ? [ ],
  network ? false,
  project ? true,
  writable ? [ ],
  nix ? false,
  extraWritablePaths ? [ ],
  roCwdWritableSubdirs ? [ ],
  roCwdMarkers ? [ ],
  roPaths ? [ ],
  rwPaths ? [ ],
  maskedRelPaths ? [ ],
  forwardSshAgent ? false,
  passEnvironment ? [ ],
  extraEnvironment ? { },
}:
let
  inherit (pkgs) lib;
  inherit ((import ./bwrap.nix { inherit pkgs; })) bwrapExec;
  runtimePackages = [
    package
    pkgs.bash
    pkgs.coreutils
    pkgs.cacert
    pkgs.tini
  ]
  ++ runtime;
  terminfo = import ./terminfo.nix { inherit pkgs; };
  closure = pkgs.closureInfo { rootPaths = runtimePackages ++ [ terminfo ]; };
  policy = pkgs.writeText "${name}-sandbox.json" (
    builtins.toJSON {
      kind = "tool";
      inherit
        name
        network
        project
        writable
        nix
        extraWritablePaths
        roCwdWritableSubdirs
        roCwdMarkers
        roPaths
        rwPaths
        maskedRelPaths
        forwardSshAgent
        passEnvironment
        extraEnvironment
        ;
      command = "${package}/bin/${executable}";
      path = lib.makeBinPath runtimePackages;
      closure = "${closure}/store-paths";
      terminfo = "${terminfo}/share/terminfo";
      shell = "${pkgs.bash}/bin/bash";
      init = "${pkgs.tini}/bin/tini";
      ca = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
      nsswitch = pkgs.writeText "tool-nsswitch.conf" "passwd: files\ngroup: files\nhosts: files dns\n";
      git = "${pkgs.gitMinimal}/bin/git";
      tmpfiles = "${pkgs.systemd}/bin/systemd-tmpfiles";
    }
  );
in
assert lib.all (
  n:
  !lib.elem n [
    ""
    "."
    ".."
  ]
  && !(lib.hasInfix "/" n)
) roCwdWritableSubdirs;
assert lib.all (
  p: p != "" && !(lib.hasPrefix "/" p) && !(lib.elem ".." (lib.splitString "/" p))
) maskedRelPaths;
(pkgs.writeShellScriptBin name ''
  exec ${pkgs.python3}/bin/python3 ${../scripts/devtools/sandbox.py} ${policy} ${bwrapExec} ${pkgs.bubblewrap}/bin/bwrap "$@"
'').overrideAttrs
  (old: {
    passthru = (old.passthru or { }) // {
      unwrapped = package;
    };
  })
