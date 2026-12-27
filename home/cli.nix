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
  kitty = config.programs.kitty;
  kittyBash = kitty.enable && kitty.package != null && kitty.shellIntegration.mode != null;
  gitDefaults = builtins.fromJSON (builtins.readFile ../data/git.json);
  exclusionCgroup = lib.removePrefix "/" (import ../lib/lockdown.nix).exclusionCgroup;
  bwrap = import ../nix/bwrap.nix { inherit pkgs; };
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
    programs.kitty.shellIntegration.enableBashIntegration = false;
    programs.bash = {
      enable = true;
      enableCompletion = true;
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
        "bat" = "bat -p";
        "sha3-224sum" = "openssl dgst -sha3-224";
        "sha3-256sum" = "openssl dgst -sha3-256";
        "sha3-384sum" = "openssl dgst -sha3-384";
        "sha3-512sum" = "openssl dgst -sha3-512";
        "sing-box-log" = "sudo journalctl -fu sing-box.service";
        "sing-box-config" = "sudo jq . /run/sing-box/config.json";
        "code." = "code .";
        "ffmpeg" = "ffmpeg -hide_banner";
        "ffplay" = "ffplay -hide_banner -nodisp -autoexit";
        "nix-repl" = "nix repl --expr '${nixpkgsExpr}'";
      };
      initExtra = lib.mkAfter ''
        ${lib.optionalString nixosConfig.services.tailscale.enable "source <(BW_SESSION=\"\" tailscale completion bash)"}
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
        bw() {
          if [[ -n ''${BW_SESSION-} ]]; then
            BW_SESSION="$BW_SESSION" command bw "$@"
          else
            command bw "$@"
          fi
        }
        bw-unlock() {
          local session
          session="$(command bw unlock --raw)" || return "$?"
          [[ -n "$session" ]] || return 1
          BW_SESSION="$session"
          export -n BW_SESSION
        }
        bw-lock() {
          local status=0
          BW_SESSION="''${BW_SESSION-}" command bw lock || status=$?
          unset BW_SESSION
          return "$status"
        }

        __zoxide_hook() {
          [[ $PWD != "''${__zoxide_pwd-}" ]] || return 0
          BW_SESSION="" zoxide add -- "$(pwd -P)" && __zoxide_pwd=$PWD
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
            done < <(BW_SESSION="" zoxide query --all --list --exclude "$(pwd -P)" -- "$@")
            return 1
          fi
        }
        __zoxide_complete() {
          COMPREPLY=()
          (( COMP_CWORD == 1 )) || return 0
          local cur=''${COMP_WORDS[COMP_CWORD]} cand
          while IFS= read -r cand; do
            if [[ -d $cand ]]; then COMPREPLY+=("$cand"); fi
          done < <(BW_SESSION="" zoxide query --all --list --exclude "$(pwd -P)" -- "$cur")
        }
        complete -o filenames -o dirnames -F __zoxide_complete z

        __site_prompt() {
          local status=$? end=$EPOCHREALTIME
          local line='\n' jobs='\j' controllers group seconds
          local bold_red="" red="" arrow="" yellow="" blue="" purple="" cyan="" reset=""
          if [[ -n ''${TERM-} && $TERM != dumb && -z ''${NO_COLOR-} ]]; then
            bold_red='\[\e[1;31m\]'
            red='\[\e[31m\]'
            arrow='\[\e[32m\]'
            yellow='\[\e[33m\]'
            blue='\[\e[34m\]'
            purple='\[\e[35m\]'
            cyan='\[\e[36m\]'
            reset='\[\e[0m\]'
          fi

          while IFS=: read -r _ controllers group; do
            if [[ ( -z $controllers || ,$controllers, == *,net_cls,* ) && $group == */${exclusionCgroup} ]]; then
              line+="''${bold_red}[DIRECT]$reset "
              break
            fi
          done < /proc/self/cgroup
          if [[ -n ''${BW_SESSION-} ]]; then line+="''${yellow}[BW]$reset "; fi

          local BW_SESSION=
          if [[ -v __site_kitty_pwd && $PWD != "$__site_kitty_pwd" ]]; then
            printf '\e]7;file://%s\a' "$(${pkgs.vte}/libexec/vte-urlencode-cwd)"
            __site_kitty_pwd=$PWD
          fi

          __site_ref=
          if [[ $(git rev-parse --is-inside-work-tree) == true ]]; then
            __site_ref=$(git symbolic-ref --quiet HEAD || git rev-parse --short HEAD)
            __site_ref=''${__site_ref#refs/heads/}
            if [[ ! -d $(git remote get-url --push laptop-git-backup) ]]; then
              line+="''${yellow}[NO BACKUP]$reset "
            fi
          fi 2>/dev/null
          if (( SHLVL >= 2 )); then line+="$yellow↕ $SHLVL$reset "; fi

          # Bash expands these variables after decoding PS1 escapes and Readline spans.
          local home=''${HOME%/}
          __site_cwd=$PWD
          if [[ $PWD == "$HOME" || $PWD == "$home" ]]; then
            __site_cwd='~'
          elif [[ -n $HOME && $PWD == "$home/"* ]]; then
            __site_cwd="~''${PWD#"$home"}"
          fi
          __site_cwd=''${__site_cwd//[[:cntrl:]]/?}
          __site_ref=''${__site_ref//[[:cntrl:]]/?}
          line+="$cyan\$__site_cwd$reset"
          if [[ -n $__site_ref ]]; then line+=" on $purple \$__site_ref$reset"; fi

          jobs=''${jobs@P}
          if (( jobs )); then
            line+=" $blue✦"
            if (( jobs > 1 )); then line+=" $jobs"; fi
            line+="$reset"
          fi
          if (( status )); then
            line+=" ''${red}exit $status$reset"
            arrow=$red
          fi
          if [[ -n ''${__site_start-} ]]; then
            seconds=$(( ( ''${end/[.,]/} - ''${__site_start/[.,]/} ) / 1000000 ))
            __site_start=
            if (( seconds >= 2 )); then
              line+=" ''${yellow}took"
              if (( seconds >= 3600 )); then line+=" $((seconds / 3600))h"; fi
              if (( seconds / 60 % 60 )); then line+=" $((seconds / 60 % 60))m"; fi
              if (( seconds % 60 )); then line+=" $((seconds % 60))s"; fi
              line+="$reset"
            fi
          fi
          line+="\n$arrow❯$reset "
          PS1=''${__site_ps1/@prompt@/"$line"}
          return "$status"
        }

        if [[ ''${PROMPT_COMMAND[0]-} != __site_prompt ]]; then
          # Bash 5.3 runs this PS0 substitution in the current shell before each command.
          __site_start=
          PS0+='${"$"}{ __site_start=$EPOCHREALTIME; }'

          # Load VTE once with its own hook slot and keep the marks it wraps around PS1.
          __site_hooks=("''${PROMPT_COMMAND[@]}")
          unset PROMPT_COMMAND
          PS1='@prompt@'
          if [[ -z ''${KITTY_INSTALLATION_DIR-} ]]; then
            source ${pkgs.vte}/etc/profile.d/vte.sh
          fi
          __site_ps1=$PS1
          if [[ -n ''${PROMPT_COMMAND-} ]]; then __site_hooks+=("BW_SESSION= $PROMPT_COMMAND"); fi
          PROMPT_COMMAND=(__site_prompt "''${__site_hooks[@]}" __zoxide_hook)
          unset __site_hooks

          ${lib.optionalString kittyBash ''
            if [[ -n ''${KITTY_INSTALLATION_DIR-} ]]; then
              KITTY_SHELL_INTEGRATION=''${KITTY_SHELL_INTEGRATION:-${lib.escapeShellArg kitty.shellIntegration.mode}}
              if [[ " $KITTY_SHELL_INTEGRATION " != *" disabled "* ]]; then
                # Report directory changes as percent-encoded OSC 7 file URLs.
                if [[ " $KITTY_SHELL_INTEGRATION " != *" no-cwd "* ]]; then
                  KITTY_SHELL_INTEGRATION+=" no-cwd"
                  __site_kitty_pwd=
                fi
                BW_SESSION="" KITTY_BASH_INJECT="" source ${kitty.package}/lib/kitty/shell-integration/bash/kitty.bash
              fi
            fi
          ''}
        fi
      '';
    };
    home.packages = [ zoxide ];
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
        mode = "ro-full";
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
