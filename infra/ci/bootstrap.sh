#!/usr/bin/env bash
# Shared by workflow bootstrap and the candidate lockfile sync in runner.sh.
set -euo pipefail

locked_infra_field() {
  local lock_file="$1"
  local field="$2"
  if [[ ! -f "$lock_file" ]]; then
    return 0
  fi
  jq -r --arg field "$field" '
    . as $lock
    | ($lock.nodes[$lock.root // "root"].inputs // {})
    | to_entries[]
    | select(.value | type == "string")
    | . as $entry
    | ($lock.nodes[$entry.value] // {}) as $node
    | select(
        (($node.locked.dir // $node.original.dir // "") == "infra")
        and (
          ((($node.locked.owner // $node.original.owner // "") == "hellodword") and (($node.locked.repo // $node.original.repo // "") == "nixos-config"))
          or ((($node.locked.url // $node.original.url // "") | test("(^|/)nixos-config(\\.git)?$")))
        )
      )
    | if $field == "key" then $entry.key else ($node.locked.rev // empty) end
  ' "$lock_file" | head -n1
}

checkout_locked_infra() {
  local clone_dir="$RUNNER_TEMP/nix-ci-infra"
  local locked_rev
  locked_rev="$(locked_infra_field "$GITHUB_WORKSPACE/flake.lock" rev)"
  if [[ "$locked_rev" =~ ^[0-9a-f]{40}$ ]]; then
    if git -C "$clone_dir" fetch --filter=blob:none --depth=1 origin "$locked_rev" 2>/dev/null \
      && git -C "$clone_dir" cat-file -e "${locked_rev}:infra/ci/runner.sh" 2>/dev/null \
      && git -C "$clone_dir" grep -q '^# nix-ci-runner-v2$' "$locked_rev" -- infra/ci/runner.sh 2>/dev/null; then
      git -C "$clone_dir" checkout --detach "$locked_rev"
      return
    else
      echo "::notice::Locked infra revision $locked_rev unavailable on origin; using default branch runner.sh."
    fi
  fi
  git -C "$clone_dir" checkout --detach origin/HEAD
}

resolve_runner() {
  local infra_dir="$GITHUB_WORKSPACE/infra"
  if [[ ! -f "$infra_dir/ci/runner.sh" ]]; then
    checkout_locked_infra
    infra_dir="$RUNNER_TEMP/nix-ci-infra/infra"
  fi
  printf 'NIX_CI_INFRA_DIR=%s\n' "$infra_dir" >> "$GITHUB_ENV"
  printf 'runner=%s/ci/runner.sh\n' "$infra_dir" >> "$GITHUB_OUTPUT"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  resolve_runner
fi
