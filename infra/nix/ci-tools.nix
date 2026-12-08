{
  pkgs,
  oranc,
  root,
}:
let
  inherit (pkgs) lib;
  python = pkgs.python3.withPackages (p: [ p.cryptography ]);
  ciDir = root + "/ci";
  source = lib.fileset.toSource {
    inherit root;
    fileset = lib.fileset.difference ciDir (
      lib.fileset.unions [
        (lib.fileset.maybeMissing (ciDir + "/__pycache__"))
        (lib.fileset.fileFilter (file: file.hasExt "pyc") ciDir)
      ]
    );
  };
  runtimeTools = [
    python
    pkgs.nix
    pkgs.git
    pkgs.gh
    pkgs.jq
    pkgs.nix-eval-jobs
    pkgs.distribution
    oranc
    pkgs.coreutils
    pkgs.findutils
    pkgs.gnugrep
    pkgs.gnused
    pkgs.gnutar
    pkgs.gzip
    pkgs.xz
    pkgs.zstd
    pkgs.bash
  ];
  nixCi = pkgs.runCommand "nix-ci" { } ''
    mkdir -p "$out/bin" "$out/libexec"
    cp -r ${source} "$out/libexec/infra"
    chmod -R u+w "$out/libexec/infra"
    ${python}/bin/python3 -I -m compileall -q --invalidation-mode unchecked-hash "$out/libexec/infra/ci"
    cat > "$out/bin/nix-ci" <<EOF
    #!${pkgs.bash}/bin/bash
    set -euo pipefail
    export NIX_CI_CALLER_PATH="\''${PATH:-}"
    export PATH="${lib.makeBinPath runtimeTools}"
    self_root="\$(cd -- "\$(dirname -- "\$(readlink -f -- "\''${BASH_SOURCE[0]}")")/.." && pwd)"
    exec ${python}/bin/python3 -IB "\$self_root/libexec/infra/ci" "\$@"
    EOF
    chmod 0755 "$out/bin/nix-ci"
  '';
in
pkgs.buildEnv {
  name = "ci-tools";
  paths = [ nixCi ] ++ runtimeTools;
}
