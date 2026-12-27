#!/usr/bin/env bash
# Run this file to launch devc. Bash sources the same file to load completions.
if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  set -euo pipefail

  image="ghcr.io/hellodword/devcontainers-dev:latest"
  argc=$#
  mode="run"
  enable_android=0
  pull_policy="missing"
  net_none=0
  has_tz_arg=0
  add_dirs=()
  docker_args=()
  ios_args=()

  # Handle devc options here and pass the remaining arguments through to docker run.
  # --pull-only never needs a workspace, shared rules or a local image.
  while (($# > 0)); do
    case "$1" in
      --pull-only)
        if ((argc != 1)); then
          echo "devc: --pull-only must be used alone" >&2
          exit 2
        fi
        exec docker image pull "$image"
        ;;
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
        add_dirs+=("${1#--add-dir=}")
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
        pull_policy="${1#--pull=}"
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
      --network=* | --net=*)
        if [[ "${1#*=}" == "none" ]]; then
          net_none=1
        else
          net_none=0
        fi
        docker_args+=("$1")
        shift
        ;;
      --network | --net)
        if (($# < 2)); then
          echo "devc: $1 requires a value" >&2
          exit 2
        fi
        if [[ "$2" == "none" ]]; then
          net_none=1
        else
          net_none=0
        fi
        docker_args+=("$1" "$2")
        shift 2
        ;;
      -e | --env)
        if (($# < 2)); then
          echo "devc: $1 requires a value" >&2
          exit 2
        fi
        if [[ "$2" == TZ || "$2" == TZ=* ]]; then
          has_tz_arg=1
        fi
        docker_args+=("$1" "$2")
        shift 2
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

  # Check physical paths for both the main workspace and --add-dir, even on --dry-run.
  home_real="$(realpath -e -- "$HOME")"
  check_workspace() {
    case "$1" in
      /|/home|/tmp|/var|"$home_real"|"$home_real"/.*|\
      /nix|/nix/*|/proc|/proc/*|/sys|/sys/*|/dev|/dev/*|/run|/run/*|\
      /etc|/etc/*|/boot|/boot/*|/root|/root/*|/persist|/persist/*|\
      /usr|/usr/*|/bin|/bin/*|/sbin|/sbin/*|/lib|/lib/*|/lib64|/lib64/*|\
      /var/lib|/var/lib/*|/var/log|/var/log/*|/var/run|/var/run/*)
        echo "devc: refusing to mount workspace: $1" >&2
        exit 2
        ;;
    esac
  }

  workdir="$(pwd -P)"
  check_workspace "$workdir"
  ro_mounts=()
  cache_mounts=()
  cache_dirs=()
  tz_env_args=()
  cache_env_args=()

  if ((has_tz_arg == 0)); then
    if [[ -n "${TZ:-}" ]]; then
      tz_env_args+=(-e "TZ=$TZ")
    else
      tz_target="$(realpath -e /etc/localtime 2>/dev/null || true)"
      if [[ "$tz_target" == */zoneinfo/* ]]; then
        tz_env_args+=(-e "TZ=${tz_target#*/zoneinfo/}")
      fi
    fi
  fi

  # Nix supplies the host cache endpoints. They are unreachable with --network=none.
  if ((net_none == 0)); then
    if [[ -n "${DEVC_HOST_STORE_CACHE_ADDR:-}" ]]; then
      cache_env_args+=(-e "DEVCONTAINER_HOST_STORE_CACHE_ADDR=$DEVC_HOST_STORE_CACHE_ADDR")
    fi
    if [[ -n "${DEVC_SHARED_CACHE_ADDR:-}" && -n "${DEVC_SHARED_CACHE_PUBKEY:-}" ]]; then
      cache_env_args+=(
        -e "DEVCONTAINER_SHARED_CACHE_ADDR=$DEVC_SHARED_CACHE_ADDR"
        -e "DEVCONTAINER_SHARED_CACHE_PUBKEY=$DEVC_SHARED_CACHE_PUBKEY"
      )
      upload_key="${DEVC_SHARED_CACHE_UPLOAD_KEY:-/persist/etc/nix/devcontainer-cache.sec}"
      if [[ -n "$upload_key" && ! -L "$upload_key" && -f "$upload_key" && -r "$upload_key" ]]; then
        upload_key_real="$(realpath -e -- "$upload_key" 2>/dev/null || true)"
        if [[ -n "$upload_key_real" && -f "$upload_key_real" && -r "$upload_key_real" ]]; then
          ro_mounts+=(-v "$upload_key_real:/run/devcontainer-nix-upload.key:ro")
        fi
      fi
    fi
  fi

  # Reserve nine characters of the hostname for a dash and a random suffix.
  repo_name="$(basename "$workdir")"
  rand_hex="$(od -vAn -N4 -tx1 /dev/urandom | tr -d ' \n' | tr '[:lower:]' '[:upper:]')"
  [[ -n "$rand_hex" ]]
  name_prefix="$(printf '%s' "$repo_name" | tr -cs '[:alnum:].-' '-')"
  name_prefix="${name_prefix#"${name_prefix%%[[:alnum:]]*}"}"
  name_prefix="${name_prefix:0:54}"
  while [[ "$name_prefix" == *[-.] ]]; do
    name_prefix="${name_prefix%?}"
  done
  [[ -n "$name_prefix" ]] || name_prefix="workspace"
  container_name="${name_prefix}-${rand_hex}"

  state_root="${XDG_STATE_HOME:-$HOME/.local/state}/devcontainers"
  codex_dir="$HOME/.codex"
  gemini_dir="$HOME/.gemini"
  paseo_dir="$HOME/.paseo/per-repo/$repo_name"
  opencode_config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/opencode"
  opencode_data_dir="${XDG_DATA_HOME:-$HOME/.local/share}/opencode"
  opencode_state_dir="${XDG_STATE_HOME:-$HOME/.local/state}/opencode"

  rule_base="$HOME/dev/workspace/agents-misc"
  for rule in AGENTS.md .agents; do
    if [[ ! -e "$rule_base/$rule" ]]; then
      echo "devc: missing $rule_base/$rule" >&2
      exit 1
    fi
  done
  rule_real="$(realpath -e -- "$rule_base")"

  add_devcontainer_guard() {
    local ws_dir="$1" ws_name="$2" ws_ro="$3" name guard_path guard_target
    for name in .devcontainer .devcontainer.json; do
      guard_path="$ws_dir/$name"
      if [[ -L "$guard_path" ]]; then
        echo "devc: refusing symlinked $guard_path" >&2
        exit 1
      fi
      if [[ ! -e "$guard_path" ]]; then
        continue
      fi
      guard_target="$(realpath -e -- "$guard_path")"
      if [[ "$guard_target" != "${ws_dir%/}/$name" ]]; then
        echo "devc: refusing $guard_path resolving outside $ws_dir: $guard_target" >&2
        exit 1
      fi
      if [[ "$name" == ".devcontainer.json" && ! -f "$guard_path" ]]; then
        echo "devc: expected a regular file at $guard_path" >&2
        exit 1
      fi
      if ((ws_ro == 0)); then
        ro_mounts+=(-v "$guard_target:/workspaces/$ws_name/$name:ro")
      fi
    done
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

  # Docker can leave empty AGENTS.md and .agents mount points in writable checkouts.
  # Reuse only those placeholders. Read-only peers need the mount points to exist already.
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

  add_devcontainer_guard "$workdir" "$repo_name" 0
  add_rule_mounts "$workdir" "$repo_name" 0

  # --add-dir accepts a sibling name or path, optionally suffixed with :ro.
  # Each basename owns exactly one mount under /workspaces.
  peer_mounts=()
  tilde='~'
  declare -A peer_sources=() peer_modes=()
  for spec in "${add_dirs[@]}"; do
    raw_spec="$spec"
    peer_ro=0
    if [[ "$raw_spec" == *:ro ]]; then
      peer_ro=1
      raw_spec="${raw_spec%:ro}"
    fi
    if [[ -z "$raw_spec" ]]; then
      echo "devc: --add-dir target cannot be empty" >&2
      exit 2
    fi
    if [[ "$raw_spec" == "$tilde" ]]; then
      candidate="$HOME"
    elif [[ "$raw_spec" == "$tilde/"* ]]; then
      candidate="$HOME/${raw_spec#"$tilde"/}"
    elif [[ "$raw_spec" != */* && "$raw_spec" != .* && -d "$HOME/dev/workspace/$raw_spec" ]]; then
      candidate="$HOME/dev/workspace/$raw_spec"
    else
      candidate="$raw_spec"
    fi
    if ! peer_dir="$(realpath -e -- "$candidate" 2>/dev/null)" || [[ ! -d "$peer_dir" ]]; then
      echo "devc: --add-dir directory does not exist: $raw_spec" >&2
      exit 2
    fi
    check_workspace "$peer_dir"
    peer_name="$(basename "$peer_dir")"
    if [[ "$peer_dir" == "$workdir" ]]; then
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
    existing_src="${peer_sources[$peer_name]:-}"
    if [[ -n "$existing_src" ]]; then
      if [[ "$existing_src" != "$peer_dir" ]]; then
        echo "devc: --add-dir basename collision on /workspaces/$peer_name: $existing_src vs $peer_dir" >&2
        exit 2
      fi
      if [[ "${peer_modes[$peer_name]}" != "$peer_ro" ]]; then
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
    fi
    add_devcontainer_guard "$peer_dir" "$peer_name" "$peer_ro"
    add_rule_mounts "$peer_dir" "$peer_name" "$peer_ro"
  done

  # Resolve the tag after pulling. Use the same image ID for the cache layout and docker run
  # so a concurrent pull cannot change the layout underneath us.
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

  # The packaged script gets the parser's store path from Nix. In a checkout it lives next to this file.
  cache_layout="${DEVC_CACHE_LAYOUT:-$(dirname -- "${BASH_SOURCE[0]}")/cache_layout.py}"
  parsed_mounts="$(
    python3 -I "$cache_layout" \
      "image $image ($image_id) label devcontainers.nix.cache-layout" \
      <<<"$layout_json"
  )"

  while IFS=$'\t' read -r cache_id cache_target cache_mode; do
    [[ -n "$cache_id" ]] || continue
    cache_mounts+=(-v "$state_root/cache/$cache_id:$cache_target")
    cache_dirs+=("$cache_mode:$state_root/cache/$cache_id")
  done <<<"$parsed_mounts"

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
    --label org.nixos-config.devc=true
    --init
    --cap-drop=ALL
    --security-opt=no-new-privileges:true
    -v "$workdir:/workspaces/$repo_name"
    "${peer_mounts[@]}"
    "${ro_mounts[@]}"
    -v "$codex_dir:/home/vscode/.codex"
    -v "$gemini_dir:/home/vscode/.gemini"
    -v "$paseo_dir:/home/vscode/.paseo"
    -v "$opencode_config_dir:/home/vscode/.config/opencode"
    -v "$opencode_data_dir:/home/vscode/.local/share/opencode"
    -v "$opencode_state_dir:/home/vscode/.local/state/opencode"
    "${cache_mounts[@]}"
    "${android_args[@]}"
    "${ios_args[@]}"
    -w "/workspaces/$repo_name"
    "${tz_env_args[@]}"
    "${cache_env_args[@]}"
    "${docker_args[@]}"
    "$image_id"
    bash
  )

  # Let Docker see only directories created with the intended owner and permissions.
  # Preview the command before creating any of them.
  if [[ "$mode" == "dry" ]]; then
    printf -v rendered '%q ' "${cmd[@]}"
    printf '%s\n' "${rendered% }"
    exit 0
  fi

  if [[ -L "$state_root" || -L "$state_root/cache" ]]; then
    echo "devc: refusing symlinked cache state directory under $state_root" >&2
    exit 1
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

  # Hold a shared advisory lock on the shared cache root while the container
  # starts and runs so idle cache reclamation waits for active sessions.
  exec 9< "$state_root/cache"
  python3 -I -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_SH)'

  for entry in "${cache_dirs[@]}"; do
    cache_dir="${entry#*:}"
    [[ -d "$cache_dir" ]] || install -d -m "${entry%%:*}" "$cache_dir"
  done

  exec "${cmd[@]}"
fi

# Bash completion shares the interactive shell, so keep command setup in the block above.
_devc_complete() {
  if ! declare -F __docker_process_completion_results >/dev/null 2>&1; then
    # shellcheck disable=SC1090
    source <(docker completion bash)
  fi

  # shellcheck disable=SC2034
  local cur prev words cword split
  COMPREPLY=()

  if declare -F _init_completion >/dev/null 2>&1; then
    _init_completion -n =: || return
  else
    __docker_init_completion -n =: || return
  fi

  words=("${words[@]:0:$cword+1}")

  local prev_args=() has_android=0 has_ios=0 has_dry_run=0 completing_add_dir=0 i
  local -A seen_peers=()
  local cur_repo=""
  cur_repo="$(basename "$(pwd -P 2>/dev/null || printf '/')" 2>/dev/null || true)"
  [[ -n "$cur_repo" && "$cur_repo" != "/" ]] && seen_peers["$cur_repo"]=1

  _devc_record_peer() {
    local raw="${1%:ro}" base
    [[ -n "$raw" ]] || return 0
    base="$(basename -- "$raw" 2>/dev/null || true)"
    [[ -n "$base" && "$base" != "/" && "$base" != "." && "$base" != ".." ]] && seen_peers["$base"]=1
  }

  # Strip devc flags before asking Docker to complete its own options and values.
  for ((i = 1; i < cword; i++)); do
    case "${words[i]}" in
      --android) has_android=1 ;;
      --ios) has_ios=1 ;;
      --dry-run) has_dry_run=1 ;;
      --add-dir=*)
        _devc_record_peer "${words[i]#--add-dir=}"
        ;;
      --add-dir)
        if ((i + 1 < cword)); then
          _devc_record_peer "${words[i + 1]}"
          ((i++))
        else
          completing_add_dir=1
        fi
        ;;
      *) prev_args+=("${words[i]}") ;;
    esac
  done

  local suppress_files=0
  if [[ $(type -t compopt) == builtin ]]; then
    suppress_files=1
  fi

  if [[ ${words[1]} == --pull-only || "$cur" == --pull-only=* || "$cur" == --android=* || "$cur" == --ios=* || "$cur" == --dry-run=* ]]; then
    ((suppress_files)) && { compopt +o default 2>/dev/null || true; }
    return
  fi

  if ((completing_add_dir)) || [[ "$cur" == --add-dir=* ]]; then
    local val_cur="$cur" eq_prefix=""
    if [[ "$cur" == --add-dir=* ]]; then
      val_cur="${cur#--add-dir=}"
      eq_prefix="--add-dir="
    fi
    if [[ "$val_cur" == *:* ]]; then
      local base_spec="${val_cur%:*}"
      mapfile -t COMPREPLY < <(compgen -W "${eq_prefix}${base_spec}:ro" -- "$cur")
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
        expanded="$HOME${expanded#"$tilde"}"
      fi
      mapfile -t COMPREPLY < <(compgen -d -- "$expanded")
      if [[ "$val_cur" == "$tilde"* ]]; then
        for ((i = 0; i < ${#COMPREPLY[@]}; i++)); do
          dir_item="${COMPREPLY[i]}"
          if [[ "$dir_item" == "$HOME"* ]]; then
            COMPREPLY[i]="$tilde${dir_item#"$HOME"}"
          fi
        done
      fi
      if [[ -n "$eq_prefix" && "${COMP_WORDBREAKS:-}" != *=* ]]; then
        COMPREPLY=("${COMPREPLY[@]/#/$eq_prefix}")
      fi
      ((suppress_files)) && { compopt -o filenames +o default 2>/dev/null || true; }
      return
    fi
    local ws_root="$HOME/dev/workspace" candidates=() entry name
    if [[ -d "$ws_root" ]]; then
      for entry in "$ws_root"/*; do
        [[ -d "$entry" ]] || continue
        name="$(basename "$entry")"
        [[ -n "${seen_peers[$name]:-}" ]] && continue
        candidates+=("${eq_prefix}${name}")
      done
    fi
    mapfile -t COMPREPLY < <(compgen -W "${candidates[*]}" -- "$cur")
    if [[ -n "$eq_prefix" && "${COMP_WORDBREAKS:-}" == *=* ]]; then
      COMPREPLY=("${COMPREPLY[@]#"$eq_prefix"}")
    fi
    ((suppress_files)) && { compopt +o default 2>/dev/null || true; }
    return
  fi

  local awaiting_arg=0 probe_err=""
  if ((${#prev_args[@]} > 0)); then
    local last_prev="${prev_args[${#prev_args[@]}-1]}"
    if [[ "$last_prev" == -* && "$last_prev" != -- && "$last_prev" != *=* ]]; then
      probe_err="$(docker __complete run "${prev_args[@]}" -- 2>&1 >/dev/null)"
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
  raw_out="$(docker __complete run "${prev_args[@]}" "$cur" 2>/dev/null)"
  directive="${raw_out##*:}"
  out="${raw_out%:*}"
  if [[ "$directive" == "$raw_out" ]]; then
    directive=0
  fi

  if [[ "$cur" == -*=* ]]; then
    cur="${cur#*=}"
  elif ((awaiting_arg == 0)); then
    local nl=$'\n' at_option_slot=0
    if ((${#prev_args[@]} == 0)); then
      at_option_slot=1
    elif [[ "$out" == -* || "$out" == *"$nl"-* ]]; then
      at_option_slot=1
    else
      local probe_out
      probe_out="$(docker __complete run "${prev_args[@]}" -- 2>/dev/null)"
      [[ "$probe_out" == --* ]] && at_option_slot=1
    fi
    if ((at_option_slot)); then
      local extra=() extra_str
      ((cword == 1)) && [[ --pull-only == "$cur"* ]] && extra+=($'--pull-only\tPull the development image and exit')
      [[ --add-dir == "$cur"* ]] && extra+=($'--add-dir\tMount additional workspace directory under /workspaces/<name>[:ro]')
      ((has_android == 0)) && [[ --android == "$cur"* ]] && extra+=($'--android\tEnable USB debugging and read-only adbkey mounts')
      ((has_ios == 0)) && [[ --ios == "$cur"* ]] && extra+=($'--ios\tConnect to iOS devices through the host usbmuxd socket')
      ((has_dry_run == 0)) && [[ --dry-run == "$cur"* ]] && extra+=($'--dry-run\tPrint docker run command without starting container')
      if ((${#extra[@]} > 0)); then
        if [[ -n "$out" && "$out" != *"$nl" ]]; then
          out+="$nl"
        fi
        printf -v extra_str '%s\n' "${extra[@]}"
        out+="${extra_str%"$nl"}"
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
