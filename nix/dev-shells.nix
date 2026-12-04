{ inputs, system }:
let
  shell =
    {
      scope,
      sandboxed ? true,
    }:
    let
      laptop = scope == "laptop";
      pkgs = inputs.${if laptop then "nixpkgs" else "nixpkgs-remote"}.legacyPackages.${system};
      tools =
        if sandboxed then
          (import ./dev-tools.nix { inherit inputs pkgs system; })
          // {
            wrangler = inputs.self.packages.${system}.wrangler;
          }
        else
          pkgs
          // {
            oranc = inputs.infra.packages.${system}.oranc;
            colmena = inputs.colmena.packages.${system}.default;
          };
      python = pkgs.python3.withPackages (
        p:
        [
          p.cryptography
          p.pyyaml
          p.dnspython
          p.h2
        ]
        ++ pkgs.lib.optional laptop p.apprise
      );
    in
    pkgs.mkShell {
      shellHook = ''
        devtools_project="$(${pkgs.gitMinimal}/bin/git rev-parse --show-toplevel)" || exit 1
        devtools_cache="$devtools_project/tmp/.cache/nixos-config-tools"
        export XDG_CACHE_HOME="$devtools_cache/shell/cache"
        export TMPDIR="$devtools_cache/shell/tmp"
        export GOCACHE="$devtools_cache/go/build"
        export GOPATH="$devtools_cache/go"
        export PYTHONNOUSERSITE=1
        export EDITOR=vim
        mkdir -p -m 700 "$XDG_CACHE_HOME" "$TMPDIR" "$HOME/.cache/nix"
        # Share the user's persistent Nix cache across development shells and wrappers.
        if [[ ! -e "$XDG_CACHE_HOME/nix" ]]; then
          ln -s "$HOME/.cache/nix" "$XDG_CACHE_HOME/nix"
        fi
      '';
      packages =
        with pkgs;
        [
          python
          openssl
          jq
          sops
          age
          gnupg
          git
          openssh
          nix
          tools.nixfmt
          nix-eval-jobs
          tools.ruff
          tools.shellcheck
          curl
          bubblewrap
          wireguard-tools
          tools.sing-box
          tools.actionlint
          vim
        ]
        ++ lib.optionals laptop [
          (import ./route-regex.nix { inherit pkgs; })
          go
          tools.hujsonfmt
          tools.restic
          mkpasswd
          tools.distribution
          tools.oranc
          tools.dnsdist
          tools.dnsproxy
          tools.dns-collector
        ]
        ++ lib.optionals (!laptop) [
          netcat-openbsd
          tools.openvpn
          tools.wrangler
          tools.colmena
        ];
    };
in
{
  laptop = shell { scope = "laptop"; };
  vps = shell { scope = "vps"; };
  laptop-container = shell {
    scope = "laptop";
    sandboxed = false;
  };
  vps-container = shell {
    scope = "vps";
    sandboxed = false;
  };
}
