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
  # Immediate children of the read-only cwd receive per-invocation storage.
  roCwdWritableSubdirs ? [ ],
  roCwdMarkers ? [ ],
  # Bind paths and environment values can use $PROJECT, $CWD, $HOME, $CACHE and $LOGS.
  # A mapped bind has a source, target and optional project-directory creation.
  roPaths ? [ ],
  rwPaths ? [ ],
  maskedRelPaths ? [ ],
  forwardSshAgent ? false,
  passEnvironment ? [ ],
  extraEnvironment ? { },
}:
let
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
      path = pkgs.lib.makeBinPath runtimePackages;
      closure = "${closure}/store-paths";
      terminfo = "${terminfo}/share/terminfo";
      shell = "${pkgs.bash}/bin/bash";
      init = "${pkgs.tini}/bin/tini";
      ca = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
      nsswitch = pkgs.writeText "tool-nsswitch.conf" "passwd: files\ngroup: files\nhosts: files dns\n";
      bwrap = "${pkgs.bubblewrap}/bin/bwrap";
      git = "${pkgs.gitMinimal}/bin/git";
      tmpfiles = "${pkgs.systemd}/bin/systemd-tmpfiles";
    }
  );
in
assert pkgs.lib.all (
  name:
  !pkgs.lib.elem name [
    ""
    "."
    ".."
  ]
  && !(pkgs.lib.hasInfix "/" name)
) roCwdWritableSubdirs;
assert pkgs.lib.all (
  path:
  path != ""
  && !(pkgs.lib.hasPrefix "/" path)
  && !(pkgs.lib.elem ".." (pkgs.lib.splitString "/" path))
) maskedRelPaths;
(pkgs.writeShellScriptBin name ''
  exec ${pkgs.python3}/bin/python3 ${../scripts/devtools/sandbox.py} ${policy} "$@"
'').overrideAttrs
  (old: {
    passthru = (old.passthru or { }) // {
      unwrapped = package;
    };
  })
