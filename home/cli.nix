{
  config,
  lib,
  pkgs,
  nixosConfig,
  ...
}:
let
  cfg =
    nixosConfig.site.cli or {
      enable = false;
      identityFile = null;
    };
  identityRuntime = "/run/site-identity/${config.home.username}/current";
  gitDefaults = builtins.fromJSON (builtins.readFile ../data/git.json);
  exclusionCgroup = lib.removePrefix "/" (import ../lib/lockdown.nix).exclusionCgroup;
  bwrap = import ../nix/bwrap.nix { inherit pkgs; };
  starshipConfig = (pkgs.formats.toml { }).generate "starship.toml" (
    lib.genAttrs
      [
        "aws"
        "azure"
        "buf"
        "localip"
        "gcloud"
        "git_status"
        "os"
        "package"
        "python"
        "sudo"
        "time"
        "vcsh"
      ]
      (_: {
        disabled = true;
      })
    // {
      shlvl.disabled = false;
      env_var = {
        SUDO_CACHED = {
          variable = "SUDO_CACHED";
          format = "as [$symbol]($style)";
          symbol = "🧙 ";
          style = "bold blue";
        };
        GIT_NOT_BACKUP = {
          variable = "GIT_NOT_BACKUP";
          format = "[❌❌❌ NOT BACKUP]($style) ";
          style = "bold yellow";
        };
        BW_UNLOCKED = {
          variable = "BW_UNLOCKED";
          format = "[BW 会话变量已设置]($style) ";
          style = "bold yellow";
        };
        NETWORK_DIRECT = {
          variable = "NETWORK_DIRECT";
          format = "[\\[DIRECT\\]]($style) ";
          style = "bold red";
        };
      };
    }
  );
  starship = bwrap {
    package = pkgs.starship;
    mode = "ro-host";
    passEnvironment = [
      "SHLVL"
      "BW_UNLOCKED"
      "NETWORK_DIRECT"
      "SUDO_CACHED"
      "GIT_NOT_BACKUP"
    ];
    storePaths = [ starshipConfig ];
    extraEnvironment = {
      STARSHIP_CONFIG = "${starshipConfig}";
      STARSHIP_SHELL = "bash";
      STARSHIP_CACHE = "/dev/shm/starship";
    };
  };
  zoxide = bwrap {
    package = pkgs.zoxide;
    mode = "scoped";
    rwBinds = [ "$HOME/.local/share/zoxide" ];
  };
  batConfig = config.xdg.configFile."bat/config".source;
  batCacheBuilder = bwrap {
    package = pkgs.bat;
    mode = "scoped";
    # Bind each configured asset through its Home Manager symlink.
    roBinds = map (file: "${config.xdg.configHome}/${file}") (
      lib.filter (lib.hasPrefix "bat/") (builtins.attrNames config.xdg.configFile)
    );
    rwBinds = [ "${config.xdg.cacheHome}/bat" ];
    extraEnvironment = {
      XDG_CONFIG_HOME = config.xdg.configHome;
      XDG_CACHE_HOME = config.xdg.cacheHome;
    };
  };
  hostSystem = pkgs.stdenv.hostPlatform.system;
  nixpkgsExpr = "(import ${pkgs.path} { system = \"${hostSystem}\"; config.allowUnfree = true; })";
in
{
  imports = [
    (lib.mkIf cfg.enable (
      import ./cli-packages.nix {
        inherit pkgs lib nixosConfig;
      }
    ))
  ];
  config = lib.mkIf cfg.enable {
    programs.bash = {
      enable = true;
      enableCompletion = true;
      enableVteIntegration = true;
      historyIgnore = [
        "ls"
        "cd"
      ];
      historyControl = [
        "ignoreboth"
        "erasedups"
      ];
      historySize = 10000;
      historyFileSize = 100000;
      shellOptions = [
        "histappend"
        "checkwinsize"
        "extglob"
        "globstar"
        "checkjobs"
      ];
      shellAliases = {
        "grep" = "grep --color=auto";
        "diff" = "diff --color=auto";
        "l" = "ls -CF";
        "la" = "ls -A";
        "ll" = "ls -alF";
        "ls" = "ls --color=auto";
        "7zaencrypt" = "7za -tzip -mem=AES256 -mx9 -p a";
        "feh" = "feh --scale-down --auto-zoom";
        "bat" = "bat -p";
        "sha3-224sum" = "openssl dgst -sha3-224";
        "sha3-256sum" = "openssl dgst -sha3-256";
        "sha3-384sum" = "openssl dgst -sha3-384";
        "sha3-512sum" = "openssl dgst -sha3-512";
        "sing-box-log" = "sudo journalctl --namespace=network -fu sing-box.service";
        "sing-box-config" = "sudo jq . /run/sing-box/config.json";
        "code." = "code .";
        "ffmpeg" = "ffmpeg -hide_banner";
        "ffplay" = "ffplay -hide_banner -nodisp -autoexit";
        "nix-repl" = "nix repl --expr '${nixpkgsExpr}'";
      };
      initExtra = lib.mkAfter ''
        ${lib.optionalString nixosConfig.services.tailscale.enable "source <(tailscale completion bash)"}
        rp() {
          local bin
          bin="$(type -P -- "$1")" || return 1
          realpath -e -- "$bin"
        }
        complete -c rp
        gen-passwd() {
          local len="''${1:-32}"
          LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c "$len"
          printf '\n'
        }
        nix-prefetch-url-sha256() {
          nix store prefetch-file --json -- "$1" | ${pkgs.jq}/bin/jq -r .hash
        }
        nix-prefetch-patch() {
          nix build --no-link --expr "(import ${pkgs.path} { system = \"${hostSystem}\"; }).fetchpatch { url = \"$1\"; hash = \"sha256-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=\"; }"
        }
        bw-unlock() {
          local session
          session="$(bw unlock --raw)" || return "$?"
          [[ -n "$session" ]] || return 1
          export BW_SESSION="$session"
        }
        bw-lock() {
          local status=0
          bw lock || status=$?
          unset BW_SESSION
          return "$status"
        }

        __zoxide_hook() {
          [[ $PWD != "''${__zoxide_pwd-}" ]] || return 0
          BW_SESSION= zoxide add -- "$(pwd -P)" && __zoxide_pwd=$PWD
        }
        z() {
          if (( $# == 0 )); then
            builtin cd -- "$HOME"
          elif (( $# == 1 )) && [[ $1 == - ]]; then
            builtin cd -
          elif (( $# == 1 )) && [[ -d $1 ]]; then
            builtin cd -- "$1"
          else
            local cand
            while IFS= read -r cand; do
              if [[ -d $cand ]] && builtin cd -- "$cand"; then return 0; fi
            done < <(zoxide query --all --list --exclude "$(pwd -P)" -- "$@")
            return 1
          fi
        }
        __zoxide_complete() {
          COMPREPLY=()
          (( COMP_CWORD == 1 )) || return 0
          local cur=''${COMP_WORDS[COMP_CWORD]} cand
          while IFS= read -r cand; do
            if [[ -d $cand ]]; then COMPREPLY+=("$cand"); fi
          done < <(zoxide query --all --list --exclude "$(pwd -P)" -- "$cur")
        }
        complete -o filenames -o dirnames -F __zoxide_complete z

        __starship_prompt() {
          local status=$? pipestatus=("''${PIPESTATUS[@]}")
          local end=$EPOCHREALTIME duration timing=() jobs='\j' controllers path raw_ps1
          if [[ -n $__starship_start ]]; then
            duration=$(( ( ''${end/[.,]/} - ''${__starship_start/[.,]/} ) / 1000 ))
            __starship_start=
            if (( duration < 0 )); then duration=0; fi
            timing=(--cmd-duration="$duration")
          fi
          jobs=''${jobs@P}
          raw_ps1="$(
            unset BW_UNLOCKED NETWORK_DIRECT SUDO_CACHED GIT_NOT_BACKUP
            if [[ -n ''${BW_SESSION:-} ]]; then export BW_UNLOCKED=1; fi
            unset BW_SESSION
            while IFS=: read -r _ controllers path; do
              if [[ ( -z $controllers || ,$controllers, == *,net_cls,* ) && $path == */${exclusionCgroup} ]]; then
                export NETWORK_DIRECT=1
                break
              fi
            done < /proc/self/cgroup
            if sudo -n true >/dev/null 2>&1; then export SUDO_CACHED=1; fi
            if git rev-parse --show-toplevel >/dev/null 2>&1 &&
                [[ ! -d $(git remote get-url --push laptop-git-backup 2>/dev/null) ]]; then
              export GIT_NOT_BACKUP=1
            fi
            starship prompt --status="$status" --pipestatus="''${pipestatus[*]}" --jobs="$jobs" \
              "''${timing[@]}" --shlvl="''${SHLVL:-1}" --terminal-width="''${COLUMNS:-80}"
          )"
          # Quote for promptvars, preserving Starship's Bash escapes and Readline spans.
          raw_ps1=''${raw_ps1//[$'\x01\x02\x03\x04']/}
          raw_ps1=''${raw_ps1//'\\'/$'\x01'}
          raw_ps1=''${raw_ps1//'\$'/$'\x02'}
          raw_ps1=''${raw_ps1//'\`'/$'\x03'}
          raw_ps1=''${raw_ps1//'\['/$'\x04['}
          raw_ps1=''${raw_ps1//'\]'/$'\x04]'}
          raw_ps1=''${raw_ps1//'\'/$'\x01'}
          raw_ps1=''${raw_ps1//'$'/'\$'}
          raw_ps1=''${raw_ps1//'`'/'\`'}
          raw_ps1=''${raw_ps1//$'\x03'/'\`'}
          raw_ps1=''${raw_ps1//$'\x02'/'\$'}
          raw_ps1=''${raw_ps1//$'\x01'/'\\'}
          # Bash decodes prompt backslashes before promptvars. Carry the quoting
          # through that pass and leave only Readline's \[ and \] active.
          raw_ps1=''${raw_ps1//'\'/'\\'}
          raw_ps1=''${raw_ps1//$'\x04'/'\'}
          PS1=$raw_ps1
          return "$status"
        }
        __starship_start=
        __starship_ready=0
        # Kitty wraps Starship's PS1. Arm the timer after every prompt hook has run.
        if [[ ''${PROMPT_COMMAND[0]-} != __starship_ready=0 ]]; then
          PROMPT_COMMAND+=(__zoxide_hook)
          PROMPT_COMMAND=('__starship_ready=0' __starship_prompt "''${PROMPT_COMMAND[@]}" '__starship_ready=1')
        fi
        trap 'if (( __starship_ready )) && [[ $BASH_COMMAND != __starship_ready=0 ]]; then
          __starship_start=$EPOCHREALTIME
          __starship_ready=0
        fi' DEBUG
      '';
    };
    home.packages = [
      starship
      zoxide
    ];
    programs.git = {
      enable = true;
      package = pkgs.git;
      settings = lib.recursiveUpdate gitDefaults {
        gpg.format = "openpgp";
      };
      includes =
        lib.optionals (cfg.identityFile != null) [
          { path = "${identityRuntime}/git-identity.conf"; }
          { path = "${identityRuntime}/git-signing.conf"; }
        ]
        ++ [ { path = "~/.config/git/local.inc"; } ];
    };
    programs.ssh = {
      enable = true;
      enableDefaultConfig = false;
      includes = [
        "~/.ssh/hosts.d/*.conf"
      ]
      ++ lib.optional (cfg.identityFile != null) "${identityRuntime}/ssh.conf";
      settings."*" = {
        HashKnownHosts = true;
        ServerAliveInterval = 30;
        ServerAliveCountMax = 60;
        IdentitiesOnly = true;
        ForwardAgent = false;
        AddKeysToAgent = "no";
        StrictHostKeyChecking = "ask";
      };
      settings.kitty = {
        header = ''Match exec "test \"$TERM\" = xterm-kitty"'';
        SetEnv.TERM = "xterm-256color";
      };
    };
    programs.gpg = {
      enable = true;
      settings = {
        no-emit-version = true;
        no-comments = true;
        keyid-format = "0xlong";
        with-fingerprint = true;
        with-keygrip = true;
        personal-cipher-preferences = "AES256 AES192 AES";
        personal-digest-preferences = "SHA512 SHA384 SHA256";
        cert-digest-algo = "SHA512";
      };
    };
    programs.bat = {
      enable = true;
      package = bwrap {
        package = pkgs.bat;
        mode = "ro-host";
        storePaths = [ batConfig ];
        extraEnvironment.BAT_CONFIG_PATH = "${batConfig}";
      };
      config = {
        theme = "base16";
        style = "numbers,changes";
      };
    };
    # Only activation needs to write the compiled syntax and theme cache.
    home.activation.batCache = lib.mkForce (
      lib.hm.dag.entryAfter [ "linkGeneration" ] ''
        (
          cd ${pkgs.emptyDirectory}
          run ${lib.getExe batCacheBuilder} cache --build
        )
      ''
    );
  };
}
