#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_root=$(cd -- "$script_dir/.." && pwd)
exec bash "$repo_root/infra/scripts/nix-cache.sh" \
  --config-file "$repo_root/nix/cache-config.nix" \
  --fragment-name "nixos-config-cache.conf" \
  "$@"
