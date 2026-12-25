#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: nix-cache.sh print [--public-only | --ci] [--project-dir <dir>] [--config-file <path>] [--fragment-name <name>]
       nix-cache.sh install [--system] [--public-only] [--project-dir <dir>] [--config-file <path>] [--fragment-name <name>]

print emits the declared caches as nix.conf settings.
install writes a managed fragment and includes it from the user's or system's nix.conf.
By default evaluates .#lib.ci.cacheConfig.<scope>.text from --project-dir (default: .);
falls back to --config-file only when explicitly provided.
--system installs into NIX_CONF_DIR (default /etc/nix); run as root for a daemon.
--public-only omits the host's local OCI proxy. --ci selects CI's loopback proxy.
EOF
}

operation=""
scope=local
system=false
project_dir="."
config_file=""
fragment_name=""

while (($# > 0)); do
  case "$1" in
    --help | -h)
      usage
      exit 0
      ;;
    print | install)
      if [[ -n $operation ]]; then
        usage >&2
        exit 2
      fi
      operation=$1
      shift
      ;;
    --public-only)
      scope=public
      shift
      ;;
    --ci)
      scope=ci
      shift
      ;;
    --system)
      system=true
      shift
      ;;
    --project-dir)
      project_dir=${2:-}
      if [[ -z $project_dir ]]; then
        usage >&2
        exit 2
      fi
      shift 2
      ;;
    --config-file)
      config_file=${2:-}
      if [[ -z $config_file ]]; then
        usage >&2
        exit 2
      fi
      shift 2
      ;;
    --fragment-name)
      fragment_name=${2:-}
      if [[ -z $fragment_name || $fragment_name == . || $fragment_name == .. || $fragment_name == *[/[:space:][:cntrl:]]* ]]; then
        printf '%s\n' '--fragment-name requires a plain filename without whitespace or control characters.' >&2
        exit 2
      fi
      shift 2
      ;;
    *)
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -z $operation || ($operation == print && $system == true) || ($operation == install && $scope == ci) ]]; then
  usage >&2
  exit 2
fi

if [[ -z $fragment_name ]]; then
  fragment_name="nixos-config-cache.conf"
fi

flake_ref=""
if [[ -z $config_file ]]; then
  if [[ ! -d $project_dir ]]; then
    printf 'Project directory does not exist: %s\n' "$project_dir" >&2
    exit 2
  fi
  resolved_dir=$(cd -- "$project_dir" && pwd)
  if [[ -f "$resolved_dir/flake.nix" ]]; then
    if [[ -e "$resolved_dir/.git" ]]; then
      flake_ref="git+file://$resolved_dir"
    elif git -C "$resolved_dir" ls-files --error-unmatch flake.nix >/dev/null 2>&1; then
      toplevel=$(git -C "$resolved_dir" rev-parse --show-toplevel)
      toplevel=$(cd -- "$toplevel" && pwd)
      if [[ $resolved_dir == "$toplevel" ]]; then
        flake_ref="git+file://$toplevel"
      else
        rel_subpath=${resolved_dir#"$toplevel"/}
        flake_ref="git+file://$toplevel?dir=$rel_subpath"
      fi
    else
      flake_ref="path:$resolved_dir"
    fi
  else
    printf 'Unable to locate flake.nix in %s; pass --project-dir or --config-file.\n' "$resolved_dir" >&2
    exit 2
  fi
fi

temporary=""
empty_nixpkgs_cfg=$(mktemp "${TMPDIR:-/tmp}/nix-cache-empty-cfg.XXXXXX")
printf '{}\n' > "$empty_nixpkgs_cfg"
cleanup() {
  rm -f -- "$empty_nixpkgs_cfg"
  if [[ -n $temporary ]]; then
    rm -f -- "$temporary"
  fi
}
trap cleanup EXIT

render() {
  local -a clean_env=(
    env
    -u NIXPKGS_ALLOW_BROKEN
    -u NIXPKGS_ALLOW_INSECURE
    -u NIXPKGS_ALLOW_UNFREE
    -u NIXPKGS_ALLOW_UNSUPPORTED_SYSTEM
    "NIXPKGS_CONFIG=$empty_nixpkgs_cfg"
  )
  if [[ -n $config_file ]]; then
    "${clean_env[@]}" \
      nix --extra-experimental-features "nix-command flakes" eval --store dummy:// --raw \
      --file "$config_file" "$scope.text"
  else
    "${clean_env[@]}" \
      nix --extra-experimental-features "nix-command flakes" eval --no-update-lock-file --raw \
      "${flake_ref}#lib.ci.cacheConfig" \
      --apply "cfg: if cfg == null then throw \"infra.lib.ci: outputs.lib.ci.cacheConfig is null; configure cacheConfig in mkProject or pass --config-file\" else cfg.${scope}.text"
  fi
}

if [[ $operation == print ]]; then
  render
  exit 0
fi

if [[ $system == true ]]; then
  config_dir=${NIX_CONF_DIR:-/etc/nix}
else
  config_dir=${XDG_CONFIG_HOME:-$HOME/.config}/nix
fi

mkdir -p -- "$config_dir"
temporary=$(mktemp "$config_dir/.${fragment_name}.XXXXXX")
render > "$temporary"
chmod 644 "$temporary"
mv -- "$temporary" "$config_dir/$fragment_name"
temporary=""

include="include $fragment_name"
if ! grep -Fxq -- "$include" "$config_dir/nix.conf" 2>/dev/null; then
  printf '\n%s\n' "$include" >> "$config_dir/nix.conf"
fi
printf 'Installed cache settings in %s/nix.conf\n' "$config_dir" >&2
if [[ $system == true ]]; then
  printf 'Restart an active nix-daemon to load its updated trust settings.\n' >&2
fi
