# Host container launchers and isolated third-party CLI wrappers.
# Untrusted third-party binaries and network/parsing utilities below run inside
# Docker containers (using gVisor runsc except host-networked mitm and NET_ADMIN
# wg-serve) rather than executing directly on the host.
{
  pkgs,
  lib ? pkgs.lib,
  nixosConfig ? { },
}:
let
  formatEndpointHost = addr: if lib.hasInfix ":" addr then "[${addr}]" else addr;
  rawBip = nixosConfig.virtualisation.docker.daemon.settings.bip or "172.17.0.1/16";
  bridgeIp = lib.head (lib.splitString "/" rawBip);
  resolveBridgeAddr =
    addr:
    if
      lib.elem addr [
        "127.0.0.1"
        "::1"
      ]
    then
      null
    else if
      lib.elem addr [
        "0.0.0.0"
        "::"
      ]
    then
      bridgeIp
    else
      addr;

  siteCache = nixosConfig.site.cache or { };
  localCacheHost =
    if (siteCache.enable or false) then
      resolveBridgeAddr (siteCache.listenAddress or "127.0.0.1")
    else
      null;
  localCacheEndpoint =
    if localCacheHost != null then
      "${formatEndpointHost localCacheHost}:${toString (siteCache.port or 37515)}"
    else
      "";

  siteContainers = nixosConfig.site.containers or { };
  hostStoreCfg = siteContainers.hostStoreCache or { };
  hostStoreHost =
    if (siteContainers.enable or false) && (hostStoreCfg.enable or false) then
      resolveBridgeAddr (hostStoreCfg.listenAddress or "172.17.0.1")
    else
      null;
  hostStoreEndpoint =
    if hostStoreHost != null then
      "${formatEndpointHost hostStoreHost}:${toString (hostStoreCfg.port or 37516)}"
    else
      "";

  devcBin = pkgs.writeShellApplication {
    name = "devc";
    runtimeInputs = with pkgs; [
      coreutils
      docker
      jq
      python3
    ];
    text = ''
      mode="run"
      enable_android=0
      pull_policy="missing"
      net_none=0
      has_tz_arg=0
      add_dirs=()
      docker_args=()
      ios_args=()
      while (($# > 0)); do
        case "$1" in
          --dry-run)
            mode="dry"
            shift
            ;;
          --android)
            enable_android=1
            shift
            ;;
          --ios)
            ios_args=(--mount "type=bind,src=/run/usbmuxd,dst=/run/usbmuxd,readonly")
            shift
            ;;
          --add-dir=*)
            add_dirs+=("''${1#--add-dir=}")
            shift
            ;;
          --add-dir)
            if (($# < 2)); then
              echo "devc: --add-dir requires a directory name or path" >&2
              exit 2
            fi
            add_dirs+=("$2")
            shift 2
            ;;
          --pull=*)
            pull_policy="''${1#--pull=}"
            shift
            ;;
          --pull)
            if (($# < 2)); then
              echo "devc: --pull requires a value (always|missing|never)" >&2
              exit 2
            fi
            pull_policy="$2"
            shift 2
            ;;
          --network=none | --net=none)
            net_none=1
            docker_args+=("$1")
            shift
            ;;
          --network | --net)
            if (($# >= 2)) && [[ "$2" == "none" ]]; then
              net_none=1
            fi
            docker_args+=("$1")
            shift
            ;;
          -e | --env)
            if (($# >= 2)) && [[ "$2" == TZ || "$2" == TZ=* ]]; then
              has_tz_arg=1
            fi
            docker_args+=("$1")
            shift
            ;;
          -eTZ | -eTZ=* | --env=TZ | --env=TZ=*)
            has_tz_arg=1
            docker_args+=("$1")
            shift
            ;;
          *)
            docker_args+=("$1")
            shift
            ;;
        esac
      done

      case "$pull_policy" in
        always | missing | never) ;;
        *)
          echo "devc: unsupported --pull policy: $pull_policy" >&2
          exit 2
          ;;
      esac

      image="ghcr.io/hellodword/devcontainers-dev:latest"
      local_cache_addr=${lib.escapeShellArg localCacheEndpoint}
      host_store_cache_addr=${lib.escapeShellArg hostStoreEndpoint}
      ro_mounts=()
      cache_mounts=()
      cache_dirs=()
      tz_env_args=()
      cache_env_args=()

      if ((has_tz_arg == 0)); then
        if [[ -n "''${TZ:-}" ]]; then
          tz_env_args+=(-e "TZ=$TZ")
        else
          tz_target="$(realpath -e /etc/localtime 2>/dev/null || true)"
          if [[ "$tz_target" == */zoneinfo/* ]]; then
            tz_env_args+=(-e "TZ=''${tz_target#*/zoneinfo/}")
          fi
        fi
      fi

      if ((net_none == 0)); then
        if [[ -n "$local_cache_addr" ]]; then
          cache_env_args+=(-e "DEVCONTAINER_LOCAL_CACHE_ADDR=$local_cache_addr")
        fi
        if [[ -n "$host_store_cache_addr" ]]; then
          cache_env_args+=(-e "DEVCONTAINER_HOST_STORE_CACHE_ADDR=$host_store_cache_addr")
        fi
      fi

      workdir="$(pwd -P)"
      repo_name="$(basename "$workdir")"
      [[ -n "$repo_name" && "$repo_name" != "/" ]] || repo_name="workspace"
      rand_hex="$(od -vAn -N4 -tx1 /dev/urandom | tr -d ' \n' | tr '[:lower:]' '[:upper:]')"
      [[ -n "$rand_hex" ]]
      name_prefix="$(printf '%s' "$repo_name" | tr -cs '[:alnum:].-' '-')"
      name_prefix="''${name_prefix#"''${name_prefix%%[[:alnum:]]*}"}"
      name_prefix="''${name_prefix:0:54}"
      while [[ "$name_prefix" == *[-.] ]]; do
        name_prefix="''${name_prefix%?}"
      done
      [[ -n "$name_prefix" ]] || name_prefix="workspace"
      container_name="''${name_prefix}-''${rand_hex}"

      state_root="''${XDG_STATE_HOME:-$HOME/.local/state}/devcontainers"
      codex_dir="$HOME/.codex"
      gemini_dir="$HOME/.gemini"
      paseo_dir="$HOME/.paseo/per-repo/$repo_name"
      opencode_config_dir="''${XDG_CONFIG_HOME:-$HOME/.config}/opencode"
      opencode_data_dir="''${XDG_DATA_HOME:-$HOME/.local/share}/opencode"
      opencode_state_dir="''${XDG_STATE_HOME:-$HOME/.local/state}/opencode"

      if [[ "$mode" == "run" ]]; then
        if [[ "$pull_policy" == "always" ]]; then
          docker image pull "$image"
        elif [[ "$pull_policy" == "missing" ]] && ! docker image inspect "$image" >/dev/null 2>&1; then
          docker image pull "$image"
        fi
      fi

      if ! inspect_json="$(docker image inspect "$image" 2>&1)"; then
        printf '%s\n' "$inspect_json" >&2
        exit 1
      fi

      image_id="$(jq -er '.[0].Id' <<<"$inspect_json")"
      layout_json="$(jq -r '.[0].Config.Labels["devcontainers.nix.cache-layout"] // empty' <<<"$inspect_json")"
      if [[ -z "$layout_json" ]]; then
        echo "devc: image $image ($image_id) is missing label devcontainers.nix.cache-layout" >&2
        exit 1
      fi

      parsed_mounts="$(
        python3 -I ${../scripts/containers}/cache_layout.py \
          "image $image ($image_id) label devcontainers.nix.cache-layout" \
          <<<"$layout_json"
      )"

      while IFS=$'\t' read -r cache_id cache_target cache_mode; do
        [[ -n "$cache_id" ]] || continue
        cache_mounts+=(-v "$state_root/cache/$cache_id:$cache_target")
        cache_dirs+=("$cache_mode:$state_root/cache/$cache_id")
      done <<<"$parsed_mounts"

      rule_base="$HOME/dev/workspace/agents-misc"
      for rule in AGENTS.md .agents; do
        if [[ ! -e "$rule_base/$rule" ]]; then
          echo "devc: missing $rule_base/$rule" >&2
          exit 1
        fi
      done
      rule_real="$(realpath -e -- "$rule_base")"
      primary_real="$(realpath -e -- "$workdir")"

      add_devcontainer_guard() {
        local ws_dir="$1" ws_name="$2" guard_target
        if [[ -e "$ws_dir/.devcontainer" ]]; then
          guard_target="$(realpath -e -- "$ws_dir/.devcontainer")"
          ro_mounts+=(-v "$guard_target:/workspaces/$ws_name/.devcontainer:ro")
        fi
      }

      rule_placeholder_matches() {
        local rule_path="$1" target="$2" entries
        [[ ! -L "$rule_path" ]] || return 1
        if [[ -d "$target" ]]; then
          [[ -d "$rule_path" ]] &&
            entries="$(ls -A -- "$rule_path" 2>/dev/null)" &&
            [[ -z "$entries" ]]
        else
          [[ -f "$rule_path" && ! -s "$rule_path" ]]
        fi
      }

      # Read-only Docker bind mounts create empty mountpoint stubs for missing AGENTS.md or .agents in writable host checkouts.
      # rule_placeholder_matches accepts the stubs for reuse. Each checkout can ignore them via .gitignore or .git/info/exclude.
      add_rule_mounts() {
        local ws_dir="$1" ws_name="$2" ws_ro="$3" rule rule_path target
        if [[ "$ws_dir" == "$rule_real" ]]; then
          return 0
        fi
        for rule in AGENTS.md .agents; do
          target="$(realpath -e -- "$rule_base/$rule")"
          if [[ ! -d "$target" && ! -f "$target" ]]; then
            echo "devc: expected a regular file or directory at $target" >&2
            exit 1
          fi
          rule_path="$ws_dir/$rule"
          if [[ -e "$rule_path" || -L "$rule_path" ]] && ! rule_placeholder_matches "$rule_path" "$target"; then
            echo "devc: refusing to shadow conflicting $rule_path" >&2
            exit 1
          fi
          if ((ws_ro == 0)) || [[ -e "$rule_path" ]]; then
            ro_mounts+=(-v "$target:/workspaces/$ws_name/$rule:ro")
          fi
        done
      }

      add_devcontainer_guard "$primary_real" "$repo_name"
      add_rule_mounts "$primary_real" "$repo_name" 0

      peer_mounts=()
      tilde='~'
      declare -A peer_sources=() peer_modes=()
      for spec in "''${add_dirs[@]}"; do
        raw_spec="$spec"
        peer_ro=0
        if [[ "$raw_spec" == *:ro ]]; then
          peer_ro=1
          raw_spec="''${raw_spec%:ro}"
        fi
        if [[ -z "$raw_spec" ]]; then
          echo "devc: --add-dir target cannot be empty" >&2
          exit 2
        fi
        if [[ "$raw_spec" == "$tilde" ]]; then
          candidate="$HOME"
        elif [[ "$raw_spec" == "$tilde/"* ]]; then
          candidate="$HOME/''${raw_spec#"$tilde"/}"
        elif [[ "$raw_spec" != */* && "$raw_spec" != .* && -d "$HOME/dev/workspace/$raw_spec" ]]; then
          candidate="$HOME/dev/workspace/$raw_spec"
        else
          candidate="$raw_spec"
        fi
        if ! peer_dir="$(realpath -e -- "$candidate" 2>/dev/null)" || [[ ! -d "$peer_dir" ]]; then
          echo "devc: --add-dir directory does not exist: $raw_spec" >&2
          exit 2
        fi
        peer_name="$(basename "$peer_dir")"
        if [[ -z "$peer_name" || "$peer_name" == "/" ]]; then
          echo "devc: --add-dir cannot mount filesystem root: $raw_spec" >&2
          exit 2
        fi
        if [[ "$peer_dir" == "$primary_real" ]]; then
          if ((peer_ro == 1)); then
            echo "devc: --add-dir cannot mount primary workspace read-only: $peer_name" >&2
            exit 2
          fi
          continue
        fi
        if [[ "$peer_name" == "$repo_name" ]]; then
          echo "devc: --add-dir basename collides with primary workspace /workspaces/$repo_name: $peer_dir" >&2
          exit 2
        fi
        existing_src="''${peer_sources[$peer_name]:-}"
        if [[ -n "$existing_src" ]]; then
          if [[ "$existing_src" != "$peer_dir" ]]; then
            echo "devc: --add-dir basename collision on /workspaces/$peer_name: $existing_src vs $peer_dir" >&2
            exit 2
          fi
          if [[ "''${peer_modes[$peer_name]}" != "$peer_ro" ]]; then
            echo "devc: conflicting --add-dir access modes for $peer_dir" >&2
            exit 2
          fi
          continue
        fi
        peer_sources["$peer_name"]="$peer_dir"
        peer_modes["$peer_name"]="$peer_ro"
        if ((peer_ro == 1)); then
          peer_mounts+=(-v "$peer_dir:/workspaces/$peer_name:ro")
        else
          peer_mounts+=(-v "$peer_dir:/workspaces/$peer_name")
          add_devcontainer_guard "$peer_dir" "$peer_name"
        fi
        add_rule_mounts "$peer_dir" "$peer_name" "$peer_ro"
      done

      android_dir="$HOME/.android"
      android_args=()
      if ((enable_android == 1)); then
        if [[ "$mode" == "run" ]]; then
          if [[ ! -d /dev/bus/usb ]]; then
            echo "devc: /dev/bus/usb is not available on the host" >&2
            exit 1
          fi
          if [[ ! -e "$android_dir/adbkey" && ! -e "$android_dir/adbkey.pub" ]] && command -v adb >/dev/null 2>&1; then
            install -d -m 0700 "$android_dir"
            adb keygen "$android_dir/adbkey"
            chmod 0600 "$android_dir/adbkey"
            chmod 0644 "$android_dir/adbkey.pub"
          fi
          if [[ ! -f "$android_dir/adbkey" || ! -f "$android_dir/adbkey.pub" ]]; then
            echo "devc: missing regular files $android_dir/adbkey(.pub); run 'adb keygen ~/.android/adbkey' first" >&2
            exit 1
          fi
          adbkey_file="$(realpath -e -- "$android_dir/adbkey")"
          adbkey_pub_file="$(realpath -e -- "$android_dir/adbkey.pub")"
        else
          adbkey_file="$android_dir/adbkey"
          adbkey_pub_file="$android_dir/adbkey.pub"
          if [[ -f "$adbkey_file" ]]; then
            adbkey_file="$(realpath -e -- "$adbkey_file")"
          fi
          if [[ -f "$adbkey_pub_file" ]]; then
            adbkey_pub_file="$(realpath -e -- "$adbkey_pub_file")"
          fi
        fi
        android_args=(
          --device-cgroup-rule='c 189:* rmw'
          -v /dev/bus/usb:/dev/bus/usb
          -v "$adbkey_file:/home/vscode/.android/adbkey:ro"
          -v "$adbkey_pub_file:/home/vscode/.android/adbkey.pub:ro"
        )
      fi

      cmd=(
        docker run --rm -it --pull=never
        --name "$container_name"
        --hostname "$container_name"
        --init
        --cap-drop=ALL
        --security-opt=no-new-privileges:true
        -v "$workdir:/workspaces/$repo_name"
        "''${peer_mounts[@]}"
        "''${ro_mounts[@]}"
        -v "$codex_dir:/home/vscode/.codex"
        -v "$gemini_dir:/home/vscode/.gemini"
        -v "$paseo_dir:/home/vscode/.paseo"
        -v "$opencode_config_dir:/home/vscode/.config/opencode"
        -v "$opencode_data_dir:/home/vscode/.local/share/opencode"
        -v "$opencode_state_dir:/home/vscode/.local/state/opencode"
        "''${cache_mounts[@]}"
        "''${android_args[@]}"
        "''${ios_args[@]}"
        -w "/workspaces/$repo_name"
        "''${tz_env_args[@]}"
        "''${cache_env_args[@]}"
        "''${docker_args[@]}"
        "$image_id"
        bash
      )

      if [[ "$mode" == "dry" ]]; then
        printf -v rendered '%q ' "''${cmd[@]}"
        printf '%s\n' "''${rendered% }"
        exit 0
      fi

      for dir in \
        "$codex_dir" \
        "$gemini_dir" \
        "$paseo_dir" \
        "$opencode_config_dir" \
        "$opencode_data_dir" \
        "$opencode_state_dir" \
        "$state_root" \
        "$state_root/cache"; do
        [[ -d "$dir" ]] || install -d -m 0700 "$dir"
      done
      for entry in "''${cache_dirs[@]}"; do
        cache_dir="''${entry#*:}"
        [[ -d "$cache_dir" ]] || install -d -m "''${entry%%:*}" "$cache_dir"
      done

      exec "''${cmd[@]}"
    '';
  };

  devcSuite =
    pkgs.runCommand "devc-suite"
      {
        nativeBuildInputs = [ pkgs.shellcheck ];
      }
      ''
        mkdir -p "$out/bin" "$out/share/bash-completion/completions"
        ln -s ${devcBin}/bin/devc "$out/bin/devc"

        cat > "$out/share/bash-completion/completions/devc" <<'EOF'
        _devc_complete() {
          if ! declare -F __docker_process_completion_results >/dev/null 2>&1; then
            # shellcheck disable=SC1091
            source "${pkgs.docker}/share/bash-completion/completions/docker.bash"
          fi

          # shellcheck disable=SC2034
          local cur prev words cword split
          COMPREPLY=()

          if declare -F _init_completion >/dev/null 2>&1; then
            _init_completion -n =: || return
          else
            __docker_init_completion -n =: || return
          fi

          words=("''${words[@]:0:$cword+1}")

          local prev_args=() has_android=0 has_ios=0 has_dry_run=0 completing_add_dir=0 i
          local -A seen_peers=()
          local cur_repo=""
          cur_repo="$(basename "$(pwd -P 2>/dev/null || printf '/')" 2>/dev/null || true)"
          [[ -n "$cur_repo" && "$cur_repo" != "/" ]] && seen_peers["$cur_repo"]=1

          _devc_record_peer() {
            local raw="''${1%:ro}" base
            [[ -n "$raw" ]] || return 0
            base="$(basename -- "$raw" 2>/dev/null || true)"
            [[ -n "$base" && "$base" != "/" && "$base" != "." && "$base" != ".." ]] && seen_peers["$base"]=1
          }

          for ((i = 1; i < cword; i++)); do
            case "''${words[i]}" in
              --android) has_android=1 ;;
              --ios) has_ios=1 ;;
              --dry-run) has_dry_run=1 ;;
              --add-dir=*)
                _devc_record_peer "''${words[i]#--add-dir=}"
                ;;
              --add-dir)
                if ((i + 1 < cword)); then
                  _devc_record_peer "''${words[i + 1]}"
                  ((i++))
                else
                  completing_add_dir=1
                fi
                ;;
              *) prev_args+=("''${words[i]}") ;;
            esac
          done

          local suppress_files=0
          if [[ $(type -t compopt) == builtin ]]; then
            suppress_files=1
          fi

          if [[ "$cur" == --android=* || "$cur" == --ios=* || "$cur" == --dry-run=* ]]; then
            ((suppress_files)) && { compopt +o default 2>/dev/null || true; }
            return
          fi

          if ((completing_add_dir)) || [[ "$cur" == --add-dir=* ]]; then
            local val_cur="$cur" eq_prefix=""
            if [[ "$cur" == --add-dir=* ]]; then
              val_cur="''${cur#--add-dir=}"
              eq_prefix="--add-dir="
            fi
            if [[ "$val_cur" == *:* ]]; then
              local base_spec="''${val_cur%:*}"
              mapfile -t COMPREPLY < <(compgen -W "''${eq_prefix}''${base_spec}:ro" -- "$cur")
              if declare -F __ltrim_colon_completions >/dev/null 2>&1; then
                __ltrim_colon_completions "$cur"
              fi
              ((suppress_files)) && { compopt +o default 2>/dev/null || true; }
              return
            fi
            local tilde='~'
            if [[ "$val_cur" == /* || "$val_cur" == .* || "$val_cur" == "$tilde"* ]]; then
              local expanded="$val_cur" dir_item
              if [[ "$expanded" == "$tilde" || "$expanded" == "$tilde/"* ]]; then
                expanded="$HOME''${expanded#"$tilde"}"
              fi
              mapfile -t COMPREPLY < <(compgen -d -- "$expanded")
              if [[ "$val_cur" == "$tilde"* ]]; then
                for ((i = 0; i < ''${#COMPREPLY[@]}; i++)); do
                  dir_item="''${COMPREPLY[i]}"
                  if [[ "$dir_item" == "$HOME"* ]]; then
                    COMPREPLY[i]="$tilde''${dir_item#"$HOME"}"
                  fi
                done
              fi
              if [[ -n "$eq_prefix" && "''${COMP_WORDBREAKS:-}" != *=* ]]; then
                COMPREPLY=("''${COMPREPLY[@]/#/$eq_prefix}")
              fi
              ((suppress_files)) && { compopt -o filenames +o default 2>/dev/null || true; }
              return
            fi
            local ws_root="$HOME/dev/workspace" candidates=() entry name
            if [[ -d "$ws_root" ]]; then
              for entry in "$ws_root"/*; do
                [[ -d "$entry" ]] || continue
                name="$(basename "$entry")"
                [[ -n "''${seen_peers[$name]:-}" ]] && continue
                candidates+=("''${eq_prefix}''${name}")
              done
            fi
            mapfile -t COMPREPLY < <(compgen -W "''${candidates[*]}" -- "$cur")
            if [[ -n "$eq_prefix" && "''${COMP_WORDBREAKS:-}" == *=* ]]; then
              COMPREPLY=("''${COMPREPLY[@]#"$eq_prefix"}")
            fi
            ((suppress_files)) && { compopt +o default 2>/dev/null || true; }
            return
          fi

          local awaiting_arg=0 probe_err=""
          if ((''${#prev_args[@]} > 0)); then
            local last_prev="''${prev_args[''${#prev_args[@]}-1]}"
            if [[ "$last_prev" == -* && "$last_prev" != -- && "$last_prev" != *=* ]]; then
              probe_err="$(${pkgs.docker}/bin/docker __complete run "''${prev_args[@]}" -- 2>&1 >/dev/null)"
              if [[ "$probe_err" == *"flag needs an argument:"* ]]; then
                awaiting_arg=1
              elif [[ "$probe_err" == *"unknown flag:"* ]]; then
                ((suppress_files)) && { compopt +o default 2>/dev/null || true; }
                return
              fi
            fi
          fi

          if [[ "$cur" != -* ]] && ((awaiting_arg == 0)); then
            ((suppress_files)) && { compopt +o default 2>/dev/null || true; }
            return
          fi

          # shellcheck disable=SC2034
          local raw_out out directive
          raw_out="$(${pkgs.docker}/bin/docker __complete run "''${prev_args[@]}" "$cur" 2>/dev/null)"
          directive="''${raw_out##*:}"
          out="''${raw_out%:*}"
          if [[ "$directive" == "$raw_out" ]]; then
            directive=0
          fi

          if [[ "$cur" == -*=* ]]; then
            cur="''${cur#*=}"
          elif ((awaiting_arg == 0)); then
            local nl=$'\n' at_option_slot=0
            if ((''${#prev_args[@]} == 0)); then
              at_option_slot=1
            elif [[ "$out" == -* || "$out" == *"$nl"-* ]]; then
              at_option_slot=1
            else
              local probe_out
              probe_out="$(${pkgs.docker}/bin/docker __complete run "''${prev_args[@]}" -- 2>/dev/null)"
              [[ "$probe_out" == --* ]] && at_option_slot=1
            fi
            if ((at_option_slot)); then
              local extra=() extra_str
              [[ --add-dir == "$cur"* ]] && extra+=($'--add-dir\tMount additional workspace directory under /workspaces/<name>[:ro]')
              ((has_android == 0)) && [[ --android == "$cur"* ]] && extra+=($'--android\tEnable USB debugging and read-only adbkey mounts')
              ((has_ios == 0)) && [[ --ios == "$cur"* ]] && extra+=($'--ios\tConnect to iOS devices through the host usbmuxd socket')
              ((has_dry_run == 0)) && [[ --dry-run == "$cur"* ]] && extra+=($'--dry-run\tPrint docker run command without starting container')
              if ((''${#extra[@]} > 0)); then
                if [[ -n "$out" && "$out" != *"$nl" ]]; then
                  out+="$nl"
                fi
                printf -v extra_str '%s\n' "''${extra[@]}"
                out+="''${extra_str%"$nl"}"
              fi
            fi
          fi

          __docker_process_completion_results
        }

        if [[ $(type -t compopt) == builtin ]]; then
          complete -o default -F _devc_complete devc
        else
          complete -o default -o nospace -F _devc_complete devc
        fi
        EOF
        shellcheck --shell=bash "$out/share/bash-completion/completions/devc"
      '';

  portForwardBin = pkgs.writeShellApplication {
    name = "docker-port-forward";
    runtimeInputs = with pkgs; [
      docker
      python3
    ];
    text = ''
      exec python3 -I ${../scripts/containers/port_forward.py} "$@"
    '';
  };

  portForwardSuite =
    pkgs.runCommand "docker-port-forward"
      {
        nativeBuildInputs = [ pkgs.shellcheck ];
      }
      ''
        mkdir -p "$out/bin" "$out/share/bash-completion/completions"
        ln -s ${portForwardBin}/bin/docker-port-forward "$out/bin/docker-port-forward"

        cat > "$out/share/bash-completion/completions/docker-port-forward" <<'EOF'
        _docker_port_forward_complete() {
          local cur="''${COMP_WORDS[COMP_CWORD]}"
          local prev=""
          if ((COMP_CWORD > 0)); then
            prev="''${COMP_WORDS[COMP_CWORD - 1]}"
          fi
          if [[ "$prev" == "--forward" ]]; then
            mapfile -t COMPREPLY < <(compgen -W "$(docker ps --format '{{.Names}}' 2>/dev/null)" -- "$cur")
            return 0
          fi
          if [[ "$cur" == -* ]]; then
            mapfile -t COMPREPLY < <(compgen -W "--forward --help -h" -- "$cur")
            return 0
          fi
        }
        complete -F _docker_port_forward_complete docker-port-forward
        EOF
        shellcheck --shell=bash "$out/share/bash-completion/completions/docker-port-forward"
      '';
in
[
  devcSuite
  portForwardSuite
  (pkgs.writeShellApplication {
    name = "apkid";
    runtimeInputs = with pkgs; [
      coreutils
      docker
    ];
    text = ''
      if (($# == 0)); then
        exec docker run --rm --init --cap-drop=ALL --security-opt=no-new-privileges:true \
          --network=none --runtime=runsc -i ghcr.io/hellodword/apkid --help
      fi
      for arg in "$@"; do
        case "$arg" in
          -h | --help | --version)
            exec docker run --rm --init --cap-drop=ALL --security-opt=no-new-privileges:true \
              --network=none --runtime=runsc -i ghcr.io/hellodword/apkid "$@"
            ;;
        esac
      done

      args=("$@")
      target_index=-1
      for ((i = ''${#args[@]} - 1; i >= 0; i--)); do
        if [[ "''${args[i]}" != -* && -e "''${args[i]}" ]]; then
          target_index=$i
          break
        fi
      done
      if ((target_index < 0)); then
        echo "apkid: target file does not exist" >&2
        exit 2
      fi

      target_path="$(realpath -e -- "''${args[target_index]}")"
      input_file="$(basename "$target_path")"
      args[target_index]="/input/$input_file"

      exec docker run --rm --init --cap-drop=ALL --security-opt=no-new-privileges:true \
        --network=none --runtime=runsc -i \
        --volume "$target_path:/input/$input_file:ro" \
        ghcr.io/hellodword/apkid "''${args[@]}"
    '';
  })
  (pkgs.writeShellApplication {
    name = "honor-downloader";
    runtimeInputs = with pkgs; [
      coreutils
      docker
    ];
    text = ''
      mkdir -p "$HOME/Downloads/honor-downloader"
      exec docker run --rm --init --cap-drop=ALL --security-opt=no-new-privileges:true \
        --runtime=runsc --name honor-downloader \
        -v "$HOME/Downloads/honor-downloader:/tmp" --user "$(id -u):$(id -g)" \
        ghcr.io/hellodword/honor-downloader "$@"
    '';
  })
  (pkgs.writeShellApplication {
    name = "gopeed";
    runtimeInputs = with pkgs; [
      coreutils
      docker
    ];
    text = ''
      mkdir -p "$HOME/Downloads/gopeed/Downloads" "$HOME/Downloads/gopeed/storage"
      exec docker run --rm --init --cap-drop=ALL --security-opt=no-new-privileges:true \
        --runtime=runsc --name gopeed \
        -v "$HOME/Downloads/gopeed/Downloads:/app/Downloads" \
        -v "$HOME/Downloads/gopeed/storage:/app/storage" \
        -p 127.0.0.1:9999:9999 --user "$(id -u):$(id -g)" \
        --entrypoint /app/gopeed liwei2633/gopeed "$@"
    '';
  })
  (pkgs.writeShellApplication {
    name = "charles";
    runtimeInputs = with pkgs; [
      coreutils
      docker
    ];
    text = ''
      mkdir -p "$HOME/Downloads/charles"
      exec docker run --rm --init --runtime=runsc --name charles \
        -v "$HOME/Downloads/charles:/home/app" \
        -p 127.0.0.1:5800:5800 -p 8888:8888 -p 8889:8889 \
        ghcr.io/hellodword/charles "$@"
    '';
  })
  (pkgs.writeShellApplication {
    name = "mitm";
    runtimeInputs = with pkgs; [
      coreutils
      docker
    ];
    text = ''
      mkdir -p "$HOME/Downloads/.mitmproxy"
      extra_args=()
      scripts_dir="$HOME/dev/playground/mitmproxy-playground/scripts"
      if [[ -d "$scripts_dir" ]]; then
        extra_args+=(-v "$scripts_dir:/home/mitmproxy/.mitmproxy/scripts" -w /home/mitmproxy/.mitmproxy/scripts)
      fi
      exec docker run --rm --init -t --name mitm --network=host \
        -v "$HOME/Downloads/.mitmproxy:/home/mitmproxy/.mitmproxy" \
        "''${extra_args[@]}" \
        mitmproxy/mitmproxy:dev mitmweb \
        --mode socks5@8889 --mode regular@8888 \
        --web-host 127.0.0.1 --web-port 8890 \
        --ignore-hosts 8.8.8.8:443 --ignore-hosts 8.8.4.4:443 \
        --ignore-hosts dns.google:443 --ignore-hosts dns.google \
        --ignore-hosts 1.1.1.1:443 --ignore-hosts 1.0.0.1:443 \
        "$@"
    '';
  })
  (pkgs.writeShellApplication {
    name = "wg-serve";
    runtimeInputs = with pkgs; [
      coreutils
      docker
    ];
    text = ''
      mkdir -p "$HOME/Downloads/wireguard-config"
      exec docker run --rm --name=wireguard --cap-add=NET_ADMIN \
        -v "$HOME/Downloads/wireguard-config:/config" \
        -e PUID="$(id -u)" -e PGID="$(id -g)" \
        -e TZ=Etc/UTC -e PEERS=1 -e PEERDNS=1.1.1.1 \
        -e PERSISTENTKEEPALIVE_PEERS=all -e LOG_CONFS=true \
        -p 51820:51820/udp \
        --sysctl=net.ipv4.conf.all.src_valid_mark=1 \
        linuxserver/wireguard:latest "$@"
    '';
  })
]
