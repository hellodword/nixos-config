{ pkgs }:
{
  package,
  name ? pkgs.lib.getName package,
  executable ? name,
  extraArgs ? [ ],
  runtime ? [ ],
  storePaths ? [ ],
  mode ? "hermetic",
  network ? false,
  unsharePid ? true,
  dieWithParent ? true,
  audioSocket ? false,
  usbDevices ? false,
  roBinds ? [ ],
  rwBinds ? [ ],
  # When this variable is unset, provide a writable XDG_CACHE_HOME/<name>.
  cacheDirEnv ? null,
  passEnvironment ? [ ],
  extraEnvironment ? { },
}:
let
  inherit (pkgs) lib;
  packages = [
    package
    pkgs.bash
    pkgs.coreutils
  ]
  ++ runtime;
  terminfo = import ./terminfo.nix { inherit pkgs; };
  closure = pkgs.closureInfo {
    rootPaths =
      packages
      ++ storePaths
      ++ [ terminfo ]
      ++ lib.optional network pkgs.cacert
      ++ lib.optional unsharePid pkgs.tini;
  };
  bwrapExec = pkgs.runCommandCC "bwrap-exec" { } ''
    "$CC" -std=c11 -O2 -Wall -Wextra -Werror ${../scripts/devtools/bwrap-exec.c} -o "$out"
  '';
  shell = "${pkgs.bash}/bin/bash";
  nsswitch = pkgs.writeText "bwrap-nsswitch.conf" "passwd: files\ngroup: files\nhosts: files dns\n";
  namespaces =
    if unsharePid then
      [
        "--unshare-all"
        "--as-pid-1"
      ]
      ++ lib.optional network "--share-net"
    else
      [
        "--unshare-ipc"
        "--unshare-uts"
        "--unshare-cgroup"
      ]
      ++ lib.optional (!network) "--unshare-net";
  variables = [
    "TERM"
    "COLORTERM"
    "NO_COLOR"
  ]
  ++ passEnvironment
  ++ lib.optional (cacheDirEnv != null) cacheDirEnv;
  environmentArgs = lib.concatLists (
    lib.mapAttrsToList (key: value: [
      "--setenv"
      key
      value
    ]) extraEnvironment
  );
in
assert lib.elem mode [
  "hermetic"
  "ro-full"
  "ro-host"
  "rw-work"
  "scoped"
];
assert mode != "ro-full" || (!network && !audioSocket && !usbDevices);
assert cacheDirEnv == null || mode == "rw-work";
assert lib.all (key: builtins.match "[a-zA-Z_][a-zA-Z0-9_]*" key != null) (
  variables ++ builtins.attrNames extraEnvironment
);
(pkgs.writeTextFile {
  inherit name;
  destination = "/bin/${name}";
  meta.mainProgram = name;
  executable = true;
  text = ''
    #!${pkgs.runtimeShell} -p
    set -euo pipefail
    forwarded=()
    for key in ${lib.escapeShellArgs variables}; do
      if [[ -v $key ]]; then forwarded+=(--setenv "$key" "''${!key}"); fi
    done
    export PATH=${pkgs.coreutils}/bin
    shopt -s nullglob dotglob
    cwd=$(pwd -P)
    home=$(realpath -m -- "''${HOME:?}")
    xdg_runtime=""
    if [[ ''${XDG_RUNTIME_DIR:-} == /* && /''${XDG_RUNTIME_DIR#/}/ != */../* ]]; then
      xdg_runtime=$(realpath -ms -- "$XDG_RUNTIME_DIR")
    fi
    mode="${mode}"
    # bwrap-exec mirrors the parent-death contract from the first option.
    args=(${lib.optionalString dieWithParent "--die-with-parent"} ${lib.escapeShellArgs namespaces}
          --unshare-user --disable-userns --cap-drop ALL --clearenv --new-session
          --tmpfs / --proc /proc --dev /dev --dir /nix/store)
    declare -A ro=() rw=() granted=() views=() slots=() raw_masks=() masks=() remount=()
    protected=()
    ${
      if mode == "ro-full" then
        ''
          sandbox_tmp=/run/bwrap-tmp
          args+=(--perms 0700 --tmpfs "$sandbox_tmp")
          for entry in /*; do
            case $entry in /proc|/dev|/sys|/run|/bin|/nix) continue ;; esac
            if [[ -L $entry ]]; then
              args+=(--symlink "$(readlink -- "$entry")" "$entry")
            elif [[ -e $entry ]]; then
              ro["$entry"]=1
            fi
          done
          for path in /nix/var/nix/profiles /run/current-system /run/booted-system /run/nixos /run/site-identity; do
            if [[ -e $path ]]; then ro["$path"]=1; fi
          done
          protected=(/tmp/.X11-unix /tmp/.ICE-unix /tmp/ssh-* /tmp/tmux-* /tmp/kitty*)
        ''
      else
        ''
          sandbox_tmp=/tmp
          args+=(--perms 01777 --tmpfs /tmp)
        ''
    }
    if [[ $mode == ro-full && -d /nix/store ]]; then
      ro[/nix/store]=1
    else
      while IFS= read -r path; do
        args+=(--ro-bind "$path" "$path")
      done < ${closure}/store-paths
    fi
    args+=(--symlink ${shell} /bin/sh --symlink ${shell} /bin/bash)

    within() { [[ $1 == "$2" || $1 == "''${2%/}/"* ]]; }
    working_root() {
      case $1 in
        /|/nix|/nix/*|/proc|/proc/*|/dev|/dev/*|/sys|/sys/*|/etc|/etc/*|/run|/run/*|\
        /boot|/boot/*|/root|/root/*|/persist|/persist/*|/usr|/usr/*|/bin|/bin/*|\
        /sbin|/sbin/*|/lib|/lib/*|/lib64|/lib64/*|/var|/var/lib|/var/lib/*|\
        /var/log|/var/log/*|/var/run|/var/run/*) return 1 ;;
      esac
      if [[ -n $xdg_runtime ]] && within "$1" "$xdg_runtime"; then return 1; fi
    }
    mounted() {
      local path=$1
      while [[ -n $path ]]; do
        if [[ -v rw["$path"] ]]; then [[ ''${2:-} != ro ]]; return; fi
        if [[ -v ro["$path"] ]]; then [[ ''${2:-} != rw ]]; return; fi
        if [[ -v masks["$path"] && -d $path && ! -L $path ]]; then return 1; fi
        path=''${path%/*}
      done
      return 1
    }
    sensitive() {
      local path
      for path in "''${protected[@]}"; do
        if within "$1" "$path"; then return 0; fi
      done
      return 1
    }

    ${lib.optionalString (mode != "hermetic" && mode != "ro-full") ''
      tmpdir=$(realpath -m -- "''${TMPDIR:-/tmp}")
      home_work_dirs=("''${home%/}"/{Downloads,Documents,Pictures,Videos,Music,Desktop,share,dev})
      protected=("$home"/{.ssh,.gnupg,.pki,.codex,.gemini,.docker,.secrets,.git-credentials,.android,backups}
                 "$home/.config"/{sops,Bitwarden,"Bitwarden CLI",site-files,opencode,mozilla/firefox,google-chrome,google-chrome-direct}
                 "$home/.cache"/{mozilla/firefox,google-chrome-direct}
                 "$home/.local/share"/{kwalletd,opencode}
                 "$home/.local/state/opencode"
                 /etc/ssh /etc/shadow /etc/gshadow
                 /etc/NetworkManager/system-connections /run/site-identity /run/secrets /persist
                 /tmp/.X11-unix /tmp/.ICE-unix /tmp/ssh-* /tmp/tmux-* /tmp/kitty*)
      declare -A protected_repos=()
      protect_repo() {
        local repo=$1
        if [[ -v protected_repos["$repo"] ]]; then return 0; fi
        protected_repos["$repo"]=1
        protected+=("$repo"/{.secrets,.config,.codex,.wrangler,keys.txt,tmp/vps} "$repo"/*.key)
      }
      scan_dev_repos() {
        local marker
        for marker in "$home/dev"/.git "$home/dev"/*/.git "$home/dev"/*/*/.git \
                      "$home/dev"/*/*/*/.git "$home/dev"/*/*/*/*/.git; do
          if [[ -d $marker || -f $marker ]]; then protect_repo "''${marker%/.git}"; fi
        done
      }
      # Linked worktrees and submodules identify their root with a .git file.
      protect_parent_repos() {
        local repo=$1
        while [[ -n $repo ]]; do
          if [[ -d "$repo/.git" || -f "$repo/.git" ]]; then protect_repo "$repo"; fi
          repo=''${repo%/*}
        done
      }
      logical_cwd=$(realpath -ms -- "$PWD")
      logical_tmpdir=$(realpath -ms -- "''${TMPDIR:-/tmp}")
      protect_parent_repos "$cwd"
      protect_parent_repos "$tmpdir"
      if [[ $logical_cwd != "$cwd" ]]; then protect_parent_repos "$logical_cwd"; fi
      if [[ $logical_tmpdir != "$tmpdir" ]]; then protect_parent_repos "$logical_tmpdir"; fi
      if [[ ( $mode == ro-host || $mode == rw-work ) && -d "$home/dev" ]]; then
        scan_dev_repos
      fi
    ''}
    ${lib.optionalString (mode != "hermetic") ''
      if [[ -n $xdg_runtime ]]; then protected+=("$xdg_runtime"); fi
      ${lib.optionalString (mode == "ro-full" || !(lib.elem "SSH_AUTH_SOCK" variables)) ''
        if [[ ''${SSH_AUTH_SOCK:-} == /* && /''${SSH_AUTH_SOCK#/}/ != */../* ]]; then
          protected+=("$(realpath -ms -- "$SSH_AUTH_SOCK")")
        fi
      ''}
    ''}

    ${lib.optionalString (mode == "ro-host" || mode == "rw-work") ''
      for path in /tmp /etc /run/current-system; do
        if [[ -d $path ]]; then ro["$path"]=1; fi
      done
      if [[ -d $home ]] && working_root "$home" && ! sensitive "$home"; then ro["$home"]=1; fi
      if [[ $mode == rw-work ]]; then
        if [[ $home != /tmp ]]; then rw[/tmp]=1; fi
        for path in "''${home_work_dirs[@]}"; do
          if [[ -d $path && ! -L $path ]] && working_root "$path" && ! sensitive "$path"; then rw["$path"]=1; fi
        done
      fi
      if working_root "$cwd" && ! within "$cwd" "$home" && ! sensitive "$PWD" && ! sensitive "$cwd"; then
        if [[ $mode == rw-work ]]; then rw["$cwd"]=1; else ro["$cwd"]=1; fi
      fi
      if [[ -d $tmpdir ]] && working_root "$tmpdir" && ! sensitive "$tmpdir" && ! sensitive "$logical_tmpdir"; then
        if [[ $mode == rw-work ]] && { ! within "$tmpdir" "$home" || mounted "$tmpdir" rw; }; then
          rw["$tmpdir"]=1
        elif ! within "$tmpdir" /tmp && ! within "$tmpdir" "$home"; then
          ro["$tmpdir"]=1
        fi
      fi
    ''}

    ${lib.optionalString (cacheDirEnv != null) ''
      if [[ -z ''${${cacheDirEnv}:-} ]]; then
        cache_home=""
        if [[ ''${XDG_CACHE_HOME:-} == /* && -d $XDG_CACHE_HOME ]] && cache_root=$(realpath -e -- "$XDG_CACHE_HOME"); then
          cache_dir=$cache_root/${lib.escapeShellArg name}
          protect_parent_repos "$cache_root"
          if working_root "$cache_root" && ! sensitive "$cache_dir" && [[ ! -L $cache_dir ]] &&
             { ! within "$cache_dir" "$home" || mounted "$cache_dir" rw; } &&
             mkdir -p -m 0700 -- "$cache_dir" 2>/dev/null && [[ -w $cache_dir && -x $cache_dir ]]; then
            rw["$cache_dir"]=1
            cache_home=$cache_root
          fi
        fi
        if [[ -z $cache_home ]]; then
          cache_home=/run/bwrap-cache
          args+=(--perms 0700 --tmpfs "$cache_home")
        fi
        args+=(--setenv XDG_CACHE_HOME "$cache_home")
      fi
    ''}

    ${lib.optionalString (mode == "scoped") ''
      scoped_home_write() {
        local root
        for root in "''${home_work_dirs[@]}" "''${!rw[@]}"; do
          if within "$root" "$home" && within "$1" "$root"; then return 0; fi
        done
        return 1
      }
      scoped_bind() {
        local kind=$1 path=$2 prefix=''${2%%/*}
        case $prefix in
          \$HOME) path=$home''${path#"$prefix"} ;;
          \$PWD) path=$cwd''${path#"$prefix"} ;;
          \$TMPDIR) path=$tmpdir''${path#"$prefix"} ;;
          \$XDG_RUNTIME_DIR)
            [[ -n ''${XDG_RUNTIME_DIR:-} ]] || return 0
            path=$XDG_RUNTIME_DIR''${path#"$prefix"} ;;
        esac
        if [[ $path != /* || /''${path#/}/ == */../* ]]; then
          echo "Invalid scoped bind: $path" >&2
          exit 1
        fi
        path=$(realpath -ms -- "$path")
        if [[ $2 == \$PWD || $2 == \$TMPDIR ]]; then
          [[ -d $path ]] && working_root "$path" && ! sensitive "$path" || return 0
          if [[ $2 == \$PWD && $PWD != "$path" ]] && { sensitive "$PWD" || sensitive "$logical_cwd"; }; then return 0; fi
          if [[ $2 == \$TMPDIR && $logical_tmpdir != "$path" ]] && sensitive "$logical_tmpdir"; then return 0; fi
          if [[ $kind == rw ]]; then
            if within "$home" "$path"; then return 0; fi
            if within "$path" "$home" && ! scoped_home_write "$path"; then return 0; fi
          fi
        else
          if [[ $path == / ]]; then echo "A scoped bind requires a path below /" >&2; exit 1; fi
          if [[ $kind == rw && ! -e $path && ! -L $path && -O $home ]] && within "$(realpath -m -- "$path")" "$home"; then
            (
              umask 077
              # The explicit mode protects the state directory on hosts with default ACLs.
              # shellcheck disable=SC2174
              mkdir -p -m 0700 -- "$path"
            )
          fi
          [[ -e $path ]] || return 0
          granted["$path"]=1
        fi
        if [[ $kind == rw ]]; then rw["$path"]=1; else ro["$path"]=1; fi
      }
      # scoped_bind resolves the literal directory variables in each policy path.
      # shellcheck disable=SC2016
      for path in ${lib.escapeShellArgs roBinds}; do scoped_bind ro "$path"; done
      # shellcheck disable=SC2016
      for path in ${lib.escapeShellArgs rwBinds}; do scoped_bind rw "$path"; done
      if [[ -d "$home/dev" ]]; then
        for path in "''${!ro[@]}" "''${!rw[@]}"; do
          if within "$path" "$home/dev" || within "$home/dev" "$path"; then
            scan_dev_repos
            break
          fi
        done
      fi
    ''}

    ${lib.optionalString audioSocket ''
      if [[ -n $xdg_runtime ]]; then
        for path in "$xdg_runtime/pulse" "$xdg_runtime/pipewire-0"; do
          if [[ -e $path ]]; then ro["$path"]=1; granted["$path"]=1; fi
        done
        args+=(--setenv XDG_RUNTIME_DIR "$xdg_runtime")
      fi
    ''}
    ${lib.optionalString usbDevices ''
      if [[ -d /dev/bus/usb ]]; then args+=(--dev-bind /dev/bus/usb /dev/bus/usb); fi
      for path in /sys/bus/usb /sys/devices; do
        if [[ -d $path ]]; then ro["$path"]=1; fi
      done
    ''}

    for path in "''${protected[@]}"; do
      if [[ ! -v granted["$path"] && ( -e $path || -L $path ) ]] && mounted "$path"; then
        raw_masks["$path"]=1
      fi
    done
    for path in "''${!raw_masks[@]}"; do
      anc=''${path%/*}
      while [[ -n $anc ]]; do
        # A closer grant restores the host view inside an otherwise empty mask.
        if [[ -v granted["$anc"] ]]; then break; fi
        if [[ -v raw_masks["$anc"] && -d $anc && ! -L $anc ]]; then continue 2; fi
        anc=''${anc%/*}
      done
      masks["$path"]=1
    done

    ${lib.optionalString (mode == "rw-work") ''
      protect_git_path() {
        local target=$1 repo=$2
        if [[ -d $target && ! -L $target ]] && ! within "$repo" "$target" &&
           [[ ! -v rw["$target"] ]] && mounted "$target" rw; then
          ro["$target"]=1
        fi
      }
      # Repository metadata stays read-only inside writable trees.
      for repo in "''${!protected_repos[@]}"; do
        git_meta="$repo/.git"
        if [[ ! -L $git_meta && ( -d $git_meta || -f $git_meta ) ]] &&
           git_real=$(realpath -e -- "$git_meta" 2>/dev/null) && [[ $git_real == "$git_meta" ]]; then
          for path in "''${!rw[@]}"; do
            if within "$path" "$git_meta"; then
              unset 'rw[$path]'
              ro["$path"]=1
            fi
          done
          if mounted "$repo" rw; then
            ro["$git_meta"]=1
          fi
        fi
      done
      for repo in "''${!protected_repos[@]}"; do
        git_meta="$repo/.git"
        if [[ -f $git_meta && ! -L $git_meta ]] &&
           git_real=$(realpath -e -- "$git_meta" 2>/dev/null) && [[ $git_real == "$git_meta" ]]; then
          IFS= read -r gitdir_line < "$git_meta" || gitdir_line=""
          if [[ $gitdir_line == "gitdir: "* ]]; then
            gitdir=''${gitdir_line#gitdir: }
            if [[ $gitdir != /* ]]; then gitdir="$repo/$gitdir"; fi
            if gitdir_real=$(realpath -e -- "$gitdir" 2>/dev/null); then
              if [[ -f "$gitdir_real/commondir" && ! -L "$gitdir_real/commondir" ]]; then
                IFS= read -r commondir_line < "$gitdir_real/commondir" || commondir_line=""
                if [[ -n $commondir_line ]]; then
                  commondir=$commondir_line
                  if [[ $commondir != /* ]]; then commondir="$gitdir_real/$commondir"; fi
                  if commondir_real=$(realpath -e -- "$commondir" 2>/dev/null); then
                    protect_git_path "$commondir_real" "$repo"
                  fi
                fi
              fi
              protect_git_path "$gitdir_real" "$repo"
            fi
          fi
        fi
      done
    ''}

    # A read-only host directory needs a private mountpoint for a missing entry
    # or a symlink. Rebuild its immediate entries on tmpfs before mounting the
    # replacement. A writable parent keeps write-through and bwrap rejects a
    # mount on a symlink there before starting the command.
    prepare_slot() {
      local cur=$1 parent
      while [[ -n ''${cur%/*} ]]; do
        parent=''${cur%/*}
        if [[ -L $cur || ! -e $cur ]] && mounted "$parent" ro; then
          views["$parent"]=1
          slots["$cur"]=1
        fi
        cur=$parent
      done
    }
    system_files=(/etc/passwd /etc/group /etc/nsswitch.conf
                  ${lib.optionalString network "/etc/hosts /etc/resolv.conf /etc/ssl/certs/ca-certificates.crt"})
    for path in "''${system_files[@]}" "''${!ro[@]}" "''${!rw[@]}" "''${!masks[@]}"; do
      prepare_slot "$path"
    done
    for path in "$home" "$cwd"; do
      if [[ ! -d $path ]]; then prepare_slot "$path"; fi
    done

    # Parent mounts precede descendants, including a HOME located under /tmp.
    paths=("''${!ro[@]}" "''${!rw[@]}" "''${!views[@]}" "''${!masks[@]}")
    if (( ''${#paths[@]} )); then
      mapfile -d "" -t paths < <(printf '%s\0' "''${paths[@]}" | LC_ALL=C sort -zu)
      wait "$!"
    fi
    mount_host_path() {
      local path=$1 entry
      if [[ -v ro["$path"] ]]; then args+=(--ro-bind "$path" "$path"); fi
      if [[ -v rw["$path"] ]]; then args+=(--bind "$path" "$path"); fi
      if [[ -v views["$path"] ]]; then
        args+=(--tmpfs "$path")
        remount["$path"]=1
        for entry in "$path"/*; do
          if [[ -v slots["$entry"] ]]; then continue; fi
          if [[ -L $entry ]]; then
            args+=(--symlink "$(readlink -- "$entry")" "$entry")
          else
            args+=(--ro-bind "$entry" "$entry")
          fi
        done
      fi
    }

    # A grant inside a masked directory needs a mountpoint on the new tmpfs.
    declare -A deferred=()
    for path in "''${paths[@]}"; do
      parent=$path
      explicit=
      while [[ -n $parent ]]; do
        if [[ -v masks["$parent"] ]]; then
          if [[ -n $explicit ]]; then deferred["$path"]=1; fi
          break
        fi
        if [[ -v granted["$parent"] ]]; then explicit=1; fi
        parent=''${parent%/*}
      done
      if [[ ! -v deferred["$path"] ]]; then mount_host_path "$path"; fi
    done

    for path in "''${paths[@]}"; do
      if [[ -v masks["$path"] ]]; then
        if [[ -d $path && ! -L $path ]]; then
          args+=(--tmpfs "$path")
          remount["$path"]=1
        else
          args+=(--ro-bind /dev/null "$path")
        fi
      elif [[ -v deferred["$path"] ]]; then
        mount_host_path "$path"
      fi
    done

    gid=$(id -g)
    user=$(id -un) || user=user
    group=$(id -gn) || group=group
    exec 3<<<"$user:x:$UID:$gid::$home:/bin/sh"
    exec 4<<<"$group:x:$gid:"
    args+=(--ro-bind-data 3 /etc/passwd --ro-bind-data 4 /etc/group
           --ro-bind ${nsswitch} /etc/nsswitch.conf --dir "$home" --dir "$cwd" --chdir "$cwd"
           --setenv HOME "$home" --setenv PWD "$cwd" --setenv LANG C.UTF-8
           --setenv PATH ${lib.makeBinPath packages})
    ${lib.optionalString network ''
      for path in /etc/resolv.conf /etc/hosts; do
        source=$path
        if [[ ! -e $source ]]; then source=${pkgs.writeText "bwrap-empty-network-file" ""}; fi
        args+=(--ro-bind "$source" "$path")
      done
      args+=(--ro-bind ${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt /etc/ssl/certs/ca-certificates.crt
             --setenv SSL_CERT_FILE /etc/ssl/certs/ca-certificates.crt)
    ''}
    ${lib.optionalString (mode == "scoped" || mode == "rw-work") ''
      if [[ -d $tmpdir ]] && mounted "$tmpdir" rw; then
        sandbox_tmp=$tmpdir
        path=$tmpdir
        while [[ -n $path && ! -v granted["$path"] ]]; do
          if [[ -v masks["$path"] ]]; then sandbox_tmp=/tmp; break; fi
          path=''${path%/*}
        done
      fi
    ''}
    args+=(--setenv TMPDIR "$sandbox_tmp" --setenv TERMINFO_DIRS ${terminfo}/share/terminfo)
    # extraEnvironment values enter the sandbox verbatim.
    # shellcheck disable=SC2016
    args+=("''${forwarded[@]}" ${lib.escapeShellArgs environmentArgs})
    for ((i=''${#paths[@]}-1; i>=0; i--)); do
      path=''${paths[i]}
      if [[ -v remount["$path"] ]]; then args+=(--remount-ro "$path"); fi
    done
    exec ${bwrapExec} ${pkgs.bubblewrap}/bin/bwrap "''${args[@]}" --remount-ro / -- ${
      lib.escapeShellArgs (
        lib.optionals unsharePid [
          "${pkgs.tini}/bin/tini"
          "-g"
          "--"
        ]
        ++ [ "${package}/bin/${executable}" ]
        ++ extraArgs
      )
    } "$@"
  '';
}).overrideAttrs
  (old: {
    passthru = (old.passthru or { }) // {
      unwrapped = package;
    };
  })
