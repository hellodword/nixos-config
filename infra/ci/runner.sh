#!/usr/bin/env bash
# nix-ci-runner-v2
# Host and container lifecycle subcommands for 3-stage distributed verify and update workflows.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
INFRA_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
NIX_DEFAULT_IMAGE="docker.io/nixos/nix@sha256:53b5ec518b696373829ea305c3c07a8c870113e44648c88ec484ef078550fd4f"

resolve_workspace_env() {
  local workspace_dir="${1:-${NIX_CI_PROJECT_DIR:-.}}"
  case "$(uname -m)" in
    x86_64) NIX_CI_SYSTEM="x86_64-linux" ;;
    aarch64 | arm64) NIX_CI_SYSTEM="aarch64-linux" ;;
    *) NIX_CI_SYSTEM="x86_64-linux" ;;
  esac
  if [[ -e "$workspace_dir/.git" ]]; then
    NIX_CI_FLAKE_REF="git+file:///workspace"
  else
    NIX_CI_FLAKE_REF="path:/workspace"
  fi
  export NIX_CI_SYSTEM NIX_CI_FLAKE_REF
}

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

effective_signing_key() {
  local raw_key default_branch
  raw_key="$(printf '%s' "${ORANC_SIGNING_KEY:-}" | tr -d '[:space:]')"
  if [[ -z "$raw_key" ]]; then
    return 0
  fi
  default_branch="${NIX_CI_DEFAULT_BRANCH:-}"
  if [[ -n "${GITHUB_REF:-}" && -n "$default_branch" && "$GITHUB_REF" != "refs/heads/${default_branch}" ]]; then
    return 0
  fi
  printf '%s' "$raw_key"
}

cmd_resolve_names() {
  local mode="verify"
  while (($# > 0)); do
    case "$1" in
      --mode)
        mode="${2:?--mode requires verify or update}"
        shift 2
        ;;
      *)
        printf 'Unknown resolve-names flag: %s\n' "$1" >&2
        exit 2
        ;;
    esac
  done

  local raw_prefix diag_prefix attempt transfer_artifact timings_prefix
  attempt="${GITHUB_RUN_ATTEMPT:-1}"
  if [[ "$mode" == "update" ]]; then
    raw_prefix="${INPUT_ARTIFACT_PREFIX:-diagnostics-update}"
    if [[ "$raw_prefix" == "diagnostics-update" && -n "${INPUT_LANE:-}" ]]; then
      diag_prefix="diagnostics-update-${INPUT_LANE}"
    else
      diag_prefix="$raw_prefix"
    fi
  else
    raw_prefix="${INPUT_ARTIFACT_PREFIX:-diagnostics-verify}"
    if [[ "$raw_prefix" == "diagnostics-verify" && -n "${INPUT_SCOPE:-}" ]]; then
      diag_prefix="diagnostics-verify-${INPUT_SCOPE}"
    else
      diag_prefix="$raw_prefix"
    fi
  fi

  transfer_artifact="transfer.${diag_prefix}.attempt-${attempt}"
  timings_prefix="timings.${diag_prefix}.attempt-${attempt}"
  {
    printf 'diagnostics-prefix=%s\n' "$diag_prefix"
    printf 'transfer-artifact=%s\n' "$transfer_artifact"
    printf 'timings-prefix=%s\n' "$timings_prefix"
  } >> "$GITHUB_OUTPUT"
}

cmd_init() {
  local update_mode=false
  local transfer_dir=""
  local stage="build"
  while (($# > 0)); do
    case "$1" in
      --update)
        update_mode=true
        shift
        ;;
      --from-transfer)
        transfer_dir="${2:?--from-transfer requires a directory path}"
        shift 2
        ;;
      --stage)
        stage="${2:?--stage requires build, vm, or finalize}"
        shift 2
        ;;
      *)
        printf 'Unknown init flag: %s\n' "$1" >&2
        exit 2
        ;;
    esac
  done

  local project_dir run_tag state build_tmp oranc_cache
  local container_name publisher_name store_volume
  local infra_sha git_remote default_branch nix_config delimiter changed commit_sha
  local public_substituters public_keys

  project_dir="$(cd -- "${GITHUB_WORKSPACE}/${INPUT_PROJECT_DIR:-.}" && pwd)"
  resolve_workspace_env "$project_dir"
  run_tag="${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
  state="${RUNNER_TEMP}/nix-ci-${run_tag}"
  build_tmp="${RUNNER_TEMP}/nix-build-${run_tag}"
  oranc_cache="${RUNNER_TEMP}/nix-ci-oranc-cache"
  container_name="nix-ci-${run_tag}"
  publisher_name="nix-ci-publisher-${run_tag}"
  store_volume="nix-ci-store-${run_tag}"
  if [[ -n "$transfer_dir" && -f "$transfer_dir/infra-rev" ]]; then
    infra_sha="$(cat "$transfer_dir/infra-rev")"
  else
    infra_sha="$(git -C "$INFRA_DIR" rev-parse HEAD 2>/dev/null || true)"
  fi
  git_remote="${GITHUB_SERVER_URL:-https://github.com}/${GITHUB_REPOSITORY}.git"
  default_branch="${NIX_CI_DEFAULT_BRANCH:-}"
  public_substituters="$(jq -er '.substituters | join(" ")' "$INFRA_DIR/nix/public-caches.json")"
  public_keys="$(jq -er '."trusted-public-keys" | join(" ")' "$INFRA_DIR/nix/public-caches.json")"

  rm -rf -- "$state" "$build_tmp"
  mkdir -p "$state" "$build_tmp" "$oranc_cache"
  cat > "$state/nix-base.conf" <<CONFIG
experimental-features = nix-command flakes
sandbox = false
accept-flake-config = false
system-features = nixos-test benchmark big-parallel
max-jobs = 1
cores = 0
fallback = true
max-substitution-jobs = 4
http-connections = 8
substituters = ${public_substituters}
trusted-public-keys = ${public_keys}
require-sigs = true
CONFIG
  cp "$state/nix-base.conf" "$state/nix.conf"

  cat > "$state/gitconfig" <<'GITCONFIG'
[safe]
  directory = /workspace
  directory = *
GITCONFIG

  nix_config="$(printf 'experimental-features = nix-command flakes\naccess-tokens = github.com=%s\n' "${GITHUB_TOKEN:-}")"
  export NIX_IMAGE="$NIX_DEFAULT_IMAGE"
  export NIX_CI_STATE="$state"
  export NIX_USER_CONF_FILES=/ci/nix.conf
  export NIX_CONFIG="$nix_config"

  delimiter="EOF_$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
  {
    printf 'NIX_IMAGE=%s\n' "$NIX_DEFAULT_IMAGE"
    printf 'NIX_CI_STATE=%s\n' "$state"
    printf 'NIX_CI_BUILD_TMP=%s\n' "$build_tmp"
    printf 'NIX_CI_ORANC_CACHE=%s\n' "$oranc_cache"
    printf 'NIX_CI_CONTAINER=%s\n' "$container_name"
    printf 'NIX_CI_PUBLISHER=%s\n' "$publisher_name"
    printf 'NIX_CI_STORE_VOLUME=%s\n' "$store_volume"
    printf 'NIX_CI_INFRA_DIR=%s\n' "$INFRA_DIR"
    printf 'NIX_CI_PROJECT_DIR=%s\n' "$project_dir"
    printf 'NIX_CI_INFRA_SHA=%s\n' "$infra_sha"
    printf 'NIX_CI_GIT_REMOTE=%s\n' "$git_remote"
    printf 'NIX_CI_DEFAULT_BRANCH=%s\n' "$default_branch"
    printf 'NIX_CI_SYSTEM=%s\n' "$NIX_CI_SYSTEM"
    printf 'NIX_CI_FLAKE_REF=%s\n' "$NIX_CI_FLAKE_REF"
    if [[ -n "${INPUT_SCOPE:-}" ]]; then
      printf 'INPUT_SCOPE=%s\n' "$INPUT_SCOPE"
    fi
    printf 'NIX_USER_CONF_FILES=/ci/nix.conf\n'
    printf 'ORANC_CACHE_MAX_BYTES=536870912\n'
    printf 'NIX_CONFIG<<%s\n%s\n%s\n' "$delimiter" "$nix_config" "$delimiter"
  } >> "$GITHUB_ENV"
  printf 'state-dir=%s\n' "$state" >> "$GITHUB_OUTPUT"

  if [[ -n "$transfer_dir" ]]; then
    if [[ ! -f "$transfer_dir/manifest.json" ]]; then
      printf 'Stage 1 transfer directory is missing manifest.json: %s\n' "$transfer_dir" >&2
      exit 1
    fi
    cp "$transfer_dir/manifest.json" "$state/manifest.json"
    if [[ "$stage" == "finalize" ]]; then
      if [[ -f "$transfer_dir/timings.jsonl" ]]; then
        cp "$transfer_dir/timings.jsonl" "$state/timings.jsonl"
      fi
      if [[ -f "$transfer_dir/evaluation.jsonl" ]]; then
        cp "$transfer_dir/evaluation.jsonl" "$state/evaluation.jsonl"
      fi
      if [[ -d "$transfer_dir/update" ]]; then
        cp -R "$transfer_dir/update" "$state/update"
      fi
    fi
    commit_sha="${NIX_CI_COMMIT_SHA:-$(git -C "$project_dir" rev-parse HEAD)}"
    if ! jq -e --arg head "$commit_sha" --argjson upgrade "${INPUT_UPGRADE:-false}" \
      'has("upgrade") == $upgrade and ($upgrade == false or .upgrade.head == $head)' \
      "$state/manifest.json" >/dev/null; then
      printf 'Transferred manifest does not match the candidate or verification mode\n' >&2
      exit 1
    fi
    printf 'NIX_CI_COMMIT_SHA=%s\n' "$commit_sha" >> "$GITHUB_ENV"
    printf 'commit-sha=%s\n' "$commit_sha" >> "$GITHUB_OUTPUT"
    return 0
  fi

  changed=true
  if [[ "$update_mode" == true ]]; then
    : "${INPUT_LANE:?INPUT_LANE is required for init --update}"
    local update_state host_uid host_gid lane_scope infra_input
    update_state="$state/update"
    rm -rf -- "$update_state"
    mkdir -p "$update_state"
    host_uid="$(id -u)"
    host_gid="$(id -g)"
    infra_input="$(locked_infra_field "$project_dir/flake.lock" key)"
    INPUT_LANE="$INPUT_LANE" \
    INFRA_INPUT="$infra_input" \
    HOST_UID="$host_uid" \
    HOST_GID="$host_gid" \
      bash "$INFRA_DIR/ci/container.sh" --rm -i \
        --volume "$INFRA_DIR:/infra:ro" \
        --volume "$project_dir:/workspace" \
        --volume "$state:/ci:ro" \
        --volume "$update_state:/candidate" \
        --env INPUT_LANE \
        --env INFRA_INPUT \
        --env HOST_UID \
        --env HOST_GID \
        --env GITHUB_TOKEN \
        --env GITHUB_RUN_ID \
        --env GITHUB_RUN_ATTEMPT \
        -- bash -euo pipefail <<'BASH'
trap 'chown -R "$HOST_UID:$HOST_GID" /workspace /candidate' EXIT
tools_root="$(nix build --no-update-lock-file --no-link --print-out-paths "path:/infra#packages.${NIX_CI_SYSTEM}.ci-tools")"
override_args=()
if [[ ! -f /workspace/infra/flake.nix && -n "${INFRA_INPUT:-}" ]]; then
  if ! nix eval --no-update-lock-file --json "${NIX_CI_FLAKE_REF}#lib.ci.schemaVersion" >/dev/null 2>&1; then
    override_args+=(--bootstrap-override-input "$INFRA_INPUT" path:/infra)
  fi
fi
"$tools_root/bin/nix-ci" update \
  --state /candidate \
  --project-dir /workspace \
  "${override_args[@]}" \
  prepare \
  --update-locks \
  --lane "$INPUT_LANE"
BASH
    if [[ -f "$update_state/update.json" ]]; then
      changed=true
      commit_sha="$(jq -er '.head' "$update_state/update.json")"
      lane_scope="$(jq -er '.scope' "$update_state/update.json")"
      git -C "$project_dir" bundle verify "$update_state/candidate.bundle" >/dev/null
      {
        printf 'INPUT_SCOPE=%s\n' "$lane_scope"
        printf 'NIX_CI_COMMIT_SHA=%s\n' "$commit_sha"
        if [[ -f "$project_dir/infra/ci/runner.sh" ]]; then
          printf 'NIX_CI_INFRA_SHA=%s\n' "$commit_sha"
        fi
      } >> "$GITHUB_ENV"
      {
        printf 'changed=true\n'
        printf 'commit-sha=%s\n' "$commit_sha"
        printf 'scope=%s\n' "$lane_scope"
      } >> "$GITHUB_OUTPUT"
      return 0
    fi

    changed=false
    commit_sha="$(git -C "$project_dir" rev-parse HEAD)"
    printf 'NIX_CI_COMMIT_SHA=%s\n' "$commit_sha" >> "$GITHUB_ENV"
    {
      printf 'changed=false\n'
      printf 'commit-sha=%s\n' "$commit_sha"
      printf 'has-vms=false\n'
      printf 'vm-groups=[]\n'
    } >> "$GITHUB_OUTPUT"
    if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
      printf 'Tracked flake inputs for lane %s are current; no update candidate created.\n' "\`${INPUT_LANE}\`" >> "$GITHUB_STEP_SUMMARY"
    fi
    return 0
  fi

  commit_sha="$(git -C "$project_dir" rev-parse HEAD)"
  printf 'NIX_CI_COMMIT_SHA=%s\n' "$commit_sha" >> "$GITHUB_ENV"
  {
    printf 'changed=%s\n' "$changed"
    printf 'commit-sha=%s\n' "$commit_sha"
  } >> "$GITHUB_OUTPUT"
}

cmd_sync_infra() {
  if [[ -f "$GITHUB_WORKSPACE/infra/ci/runner.sh" ]]; then
    return 0
  fi
  local clone_dir="$RUNNER_TEMP/nix-ci-infra"
  local locked_rev="" checked_out=false default_ref infra_sha
  locked_rev="$(locked_infra_field "$GITHUB_WORKSPACE/flake.lock" rev)"
  if [[ "$locked_rev" =~ ^[0-9a-f]{40}$ ]]; then
    if git -C "$clone_dir" fetch --filter=blob:none --depth=1 origin "$locked_rev" 2>/dev/null \
      && git -C "$clone_dir" cat-file -e "${locked_rev}:infra/ci/runner.sh" 2>/dev/null \
      && git -C "$clone_dir" grep -q '^# nix-ci-runner-v2$' "$locked_rev" -- infra/ci/runner.sh 2>/dev/null; then
      git -C "$clone_dir" checkout --detach "$locked_rev"
      checked_out=true
    else
      echo "::notice::Candidate locked infra revision $locked_rev unavailable on origin; using default branch runner.sh."
    fi
  fi
  if [[ "$checked_out" != true ]]; then
    default_ref="$(git -C "$clone_dir" for-each-ref --format='%(refname:short)' refs/heads/ | head -n1)"
    if [[ -n "$default_ref" ]]; then
      git -C "$clone_dir" checkout "$default_ref"
    fi
  fi
  infra_sha="$(git -C "$clone_dir/infra" rev-parse HEAD 2>/dev/null || true)"
  printf 'NIX_CI_INFRA_SHA=%s\n' "$infra_sha" >> "$GITHUB_ENV"
  exit 0
}

cmd_prepare_host() {
  local need_kvm=true
  while (($# > 0)); do
    case "$1" in
      --no-kvm)
        need_kvm=false
        shift
        ;;
      *)
        printf 'Unknown prepare-host flag: %s\n' "$1" >&2
        exit 2
        ;;
    esac
  done

  local container_pid oranc_root scope_json
  local -a extra_docker_args=()
  resolve_workspace_env "$NIX_CI_PROJECT_DIR"
  date -u +%FT%TZ > "$NIX_CI_STATE/started"
  docker volume create "$NIX_CI_STORE_VOLUME" >/dev/null

  df -h / /mnt || df -h /
  sudo rm -rf -- \
    /usr/local/lib/android \
    /usr/share/dotnet \
    /opt/ghc \
    /usr/local/.ghcup \
    /usr/share/swift \
    /usr/local/share/boost
  if [[ ! -f "$NIX_CI_STATE/swap" ]]; then
    sudo fallocate -l 8G "$NIX_CI_STATE/swap"
    sudo chmod 600 "$NIX_CI_STATE/swap"
    sudo mkswap "$NIX_CI_STATE/swap"
    sudo swapon "$NIX_CI_STATE/swap"
  fi
  free -h

  if [[ -f "$NIX_CI_STATE/manifest.json" ]]; then
    scope_json="$(jq '{cache, driverKvm: any(.groups[]?; .kvm == true or .vm != null)}' "$NIX_CI_STATE/manifest.json")"
  else
    scope_json="$(
      bash "$NIX_CI_INFRA_DIR/ci/container.sh" --rm \
        --volume "$NIX_CI_STORE_VOLUME:/nix" \
        --volume "$NIX_CI_PROJECT_DIR:/workspace:ro" \
        --volume "$NIX_CI_STATE:/ci:ro" \
        -- nix eval --no-update-lock-file --json "${NIX_CI_FLAKE_REF}#lib.ci.metadata" |
        jq -ce --arg scope "${INPUT_SCOPE:-}" '.scopes[if $scope == "" then .defaultScope else $scope end]'
    )"
  fi
  if ! jq -e '.driverKvm or (.vmGroups | length > 0)' <<<"$scope_json" >/dev/null; then
    need_kvm=false
  fi
  if [[ "$need_kvm" == true ]]; then
    sudo modprobe kvm
    test -c /dev/kvm
    sudo chmod 666 /dev/kvm
    extra_docker_args+=(--device /dev/kvm)
    printf 'extra-system-features = kvm\n' >> "$NIX_CI_STATE/nix-base.conf"
  fi
  cp "$NIX_CI_STATE/nix-base.conf" "$NIX_CI_STATE/nix.conf"
  jq -r '"extra-trusted-public-keys = " + ((.cache.trustedPublicKeys // []) | join(" "))' \
    <<<"$scope_json" >> "$NIX_CI_STATE/nix.conf"

  bash "$NIX_CI_INFRA_DIR/ci/container.sh" --detach --name "$NIX_CI_CONTAINER" \
    "${extra_docker_args[@]}" \
    --volume "$NIX_CI_STORE_VOLUME:/nix" \
    --volume "$NIX_CI_PROJECT_DIR:/workspace:ro" \
    --volume "$NIX_CI_STATE:/ci" \
    --volume "$NIX_CI_BUILD_TMP:/build" \
    --volume "$NIX_CI_ORANC_CACHE:/oranc-cache" \
    --env TMPDIR=/build \
    -- sleep infinity

  container_pid="$(docker inspect --format '{{.State.Pid}}' "$NIX_CI_CONTAINER")"
  env -u RUNNER_TRACKING_ID setsid python3 -IB "$NIX_CI_INFRA_DIR/ci" report monitor \
    --state "$NIX_CI_STATE" \
    --container-pid "$container_pid" \
    > "$NIX_CI_STATE/monitor.log" 2>&1 < /dev/null &
  printf '%s\n' "$!" > "$NIX_CI_STATE/monitor.pid"

  docker exec "$NIX_CI_CONTAINER" bash -euo pipefail -c \
    'nix eval --no-update-lock-file --raw "${NIX_CI_FLAKE_REF}#lib.ci.tools.${NIX_CI_SYSTEM}.oranc.outPath" > /ci/oranc-root'

  oranc_root="$(cat "$NIX_CI_STATE/oranc-root")"
  printf 'oranc-key=oranc-%s\n' "${oranc_root##*/}" >> "$GITHUB_OUTPUT"
}

cmd_bootstrap_oranc() {
  python3 -IB "$NIX_CI_INFRA_DIR/ci" report run --state "$NIX_CI_STATE" --phase oranc -- \
    docker exec -i "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
expected_oranc="$(cat /ci/oranc-root)"
if compgen -G '/oranc-cache/*.narinfo' > /dev/null; then
  if ! NIX_USER_CONF_FILES=/ci/nix.conf nix copy --from file:///oranc-cache --option require-sigs true "$expected_oranc"; then
    find /oranc-cache -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
    echo '::warning::Unable to import the oranc cache; continuing with normal Nix build.'
  fi
fi
oranc_root="$(nix build --no-update-lock-file --no-link --print-out-paths "${NIX_CI_FLAKE_REF}#lib.ci.tools.${NIX_CI_SYSTEM}.oranc")"
printf '%s\n' "$oranc_root" > /ci/oranc-root
printf '%s\n' "$oranc_root/bin/oranc" > /ci/oranc
nix path-info --closure-size "$oranc_root" > /ci/oranc-size
BASH
}

cmd_export_oranc() {
  local closure_bytes host_uid host_gid archive_bytes signing_key
  read -r _ closure_bytes < "$NIX_CI_STATE/oranc-size"
  if (( closure_bytes > ORANC_CACHE_MAX_BYTES )); then
    echo 'skip-reason=Runtime closure exceeds the size limit' >> "$GITHUB_OUTPUT"
    return 0
  fi
  host_uid="$(id -u)"
  host_gid="$(id -g)"
  signing_key="$(effective_signing_key)"
  ORANC_SIGNING_KEY="$signing_key" \
    bash "$NIX_CI_INFRA_DIR/ci/container.sh" --rm -i --network none \
      --volume "$NIX_CI_STORE_VOLUME:/nix" \
      --volume "$NIX_CI_STATE:/ci:ro" \
      --volume "$NIX_CI_INFRA_DIR:/infra:ro" \
      --volume "$NIX_CI_ORANC_CACHE:/oranc-cache" \
      --env ORANC_SIGNING_KEY \
      --env HOST_UID="$host_uid" \
      --env HOST_GID="$host_gid" \
      -- bash -euo pipefail <<'BASH'
export PATH="$(cat /ci/tools)/bin"
oranc_root="$(cat /ci/oranc-root)"
find /oranc-cache -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
if [[ -n "$ORANC_SIGNING_KEY" ]]; then
  printf '%s' "$ORANC_SIGNING_KEY" | nix store sign --recursive --key-file /dev/stdin "$oranc_root"
  unset ORANC_SIGNING_KEY
fi
cd /infra/ci
signed="$(python3 -sEB -c 'import cache, sys; print(cache.closure_signed(sys.argv[1]))' "$oranc_root")"
if [[ "$signed" != True ]]; then
  exit 0
fi
nix copy --to "file:///oranc-cache?compression=none" "$oranc_root"
chown -R "$HOST_UID:$HOST_GID" /oranc-cache
BASH
  if ! compgen -G "$NIX_CI_ORANC_CACHE/*.narinfo" >/dev/null; then
    echo 'skip-reason=Runtime closure lacks trusted signatures' >> "$GITHUB_OUTPUT"
    return 0
  fi
  archive_bytes="$(du -sb "$NIX_CI_ORANC_CACHE" | cut -f1)"
  echo "archive-bytes=$archive_bytes" >> "$GITHUB_OUTPUT"
  if (( archive_bytes > ORANC_CACHE_MAX_BYTES )); then
    rm -rf -- "${NIX_CI_ORANC_CACHE:?}"/*
    echo 'skip-reason=Exported cache exceeds the size limit' >> "$GITHUB_OUTPUT"
    return 0
  fi
  echo 'ready=true' >> "$GITHUB_OUTPUT"
}

cmd_start_tools_and_proxy() {
  (
    umask 077
    printf 'machine 127.0.0.2\nlogin %s\npassword %s\n' \
      "$ORANC_USERNAME" "$ORANC_PASSWORD" > "$NIX_CI_STATE/oranc.netrc"
  )
  python3 -IB "$NIX_CI_INFRA_DIR/ci" report run --state "$NIX_CI_STATE" --phase tools -- \
    docker exec -i "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
tools_root="$(nix build --no-update-lock-file --no-link --print-out-paths "${NIX_CI_FLAKE_REF}#lib.ci.tools.${NIX_CI_SYSTEM}.ci-tools")"
printf '%s\n' "$tools_root" > /ci/tools
export PATH="$tools_root/bin"
export PYTHONNOUSERSITE=1

RUST_LOG=oranc=info,oranc::registry=debug \
  "$(cat /ci/oranc)" server --listen 127.0.0.2:37515 < /dev/null 2>&1 | \
  python3 -IuB -c '
import datetime, sys
for line in sys.stdin:
    print(datetime.datetime.now(datetime.timezone.utc).isoformat() + " " + line.rstrip())
' > /ci/oranc.log 2>&1 &
proxy_pid=$!
proxy_ready=false
for ((attempt=0; attempt<50; attempt++)); do
  if (exec 3<>/dev/tcp/127.0.0.2/37515) 2>/dev/null; then
    proxy_ready=true
    break
  fi
  kill -0 "$proxy_pid"
  sleep 0.1
done
if [[ "$proxy_ready" != true ]]; then
  cat /ci/oranc.log >&2 || true
  echo 'Local oranc cache proxy did not start listening on 127.0.0.2:37515.' >&2
  exit 1
fi
BASH
}

cmd_evaluate_manifest() {
  docker exec -i \
    --env INPUT_SCOPE="${INPUT_SCOPE:-}" \
    --env INPUT_UPGRADE="${INPUT_UPGRADE:-false}" \
    "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
export PATH="$(cat /ci/tools)/bin"
export PYTHONNOUSERSITE=1
eval_args=(--project-dir /workspace --state /ci)
if [[ -n "${INPUT_SCOPE:-}" ]]; then
  eval_args+=(--scope "$INPUT_SCOPE")
fi
if [[ "$INPUT_UPGRADE" == true ]]; then
  eval_args+=(--upgrade)
fi
nix-ci evaluate "${eval_args[@]}"
BASH

  if [[ -n "${INPUT_EXPORT_JOB:-}" ]]; then
    if ! jq -e --arg job "$INPUT_EXPORT_JOB" '(.exportJobs // []) | index($job) != null' "$NIX_CI_STATE/manifest.json" >/dev/null; then
      printf "export-job '%s' is not declared in outputs.lib.ci.scopes.<scope>.exportJobs.\n" "$INPUT_EXPORT_JOB" >&2
      exit 1
    fi
  fi
}

cmd_setup_cache() {
  local read_only="$1"
  local skip_initialize="$2"
  local signing_key="" cache_mode publish_flag=false
  if [[ "$read_only" != true ]]; then
    signing_key="$(effective_signing_key)"
  fi
  cache_mode="$(jq -r '.cache.mode // "none"' "$NIX_CI_STATE/manifest.json")"

  if [[ -n "$signing_key" && "$cache_mode" != "none" ]]; then
    publish_flag=true
    if jq -e '.upgrade != null' "$NIX_CI_STATE/manifest.json" >/dev/null; then
      docker exec "$NIX_CI_CONTAINER" bash -euo pipefail -c \
        '"$(cat /ci/tools)/bin/nix-ci" cache probe-target --state /ci'
    fi
    ORANC_SIGNING_KEY="$signing_key" \
    SKIP_INITIALIZE="$skip_initialize" \
      bash "$NIX_CI_INFRA_DIR/ci/container.sh" --rm -i \
        --volume "$NIX_CI_STORE_VOLUME:/nix:ro" \
        --volume "$NIX_CI_INFRA_DIR:/infra:ro" \
        --volume "$NIX_CI_STATE:/ci:ro" \
        --env ORANC_USERNAME \
        --env ORANC_PASSWORD \
        --env ORANC_SIGNING_KEY \
        --env SKIP_INITIALIZE \
        -- bash -euo pipefail <<'BASH'
export PATH="$(cat /ci/tools)/bin"
cd /infra/ci
python3 -sEB - <<'PY'
import os
from pathlib import Path

import cache

cache.initialize_targets(Path("/ci"), skip_initialize=os.environ["SKIP_INITIALIZE"] == "true")
PY
BASH
  fi

  docker exec -i \
    --env PUBLISH_CACHE="$publish_flag" \
    "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
export PATH="$(cat /ci/tools)/bin"
export PYTHONNOUSERSITE=1
extra_args=()
if [[ "$PUBLISH_CACHE" == true ]]; then
  extra_args+=(--publish)
fi
nix-ci cache configure-client --state /ci "${extra_args[@]}"
BASH

  printf 'publish=%s\n' "$publish_flag" >> "$GITHUB_OUTPUT"
}

cmd_start_runtime() {
  local read_only=false skip_initialize=false do_prepare_exports=false
  while (($# > 0)); do
    case "$1" in
      --read-only)
        read_only=true
        shift
        ;;
      --skip-initialize)
        skip_initialize=true
        shift
        ;;
      --prepare-exports)
        do_prepare_exports=true
        shift
        ;;
      *)
        printf 'Unknown start-runtime flag: %s\n' "$1" >&2
        exit 2
        ;;
    esac
  done

  cmd_bootstrap_oranc
  cmd_start_tools_and_proxy
  if [[ ! -f "$NIX_CI_STATE/manifest.json" ]]; then
    cmd_evaluate_manifest
  fi
  cmd_setup_cache "$read_only" "$skip_initialize"
  if [[ "$do_prepare_exports" == true ]]; then
    cmd_prepare_exports
  fi
}

start_publisher_if_enabled() {
  local group_name="${1:-}"
  local signing_key cache_mode
  publish_flag=false
  signing_key="$(effective_signing_key)"
  cache_mode="$(jq -r '.cache.mode // "none"' "$NIX_CI_STATE/manifest.json")"
  if [[ -z "$signing_key" || "$cache_mode" != "incremental" ]]; then
    return 0
  fi
  if [[ -f "$NIX_CI_STATE/cache/status.json" ]] && jq -e '.result == "success"' "$NIX_CI_STATE/cache/status.json" >/dev/null; then
    return 0
  fi

  ORANC_SIGNING_KEY="$signing_key" \
    bash "$NIX_CI_INFRA_DIR/ci/container.sh" --detach --name "$NIX_CI_PUBLISHER" \
      --network "container:$NIX_CI_CONTAINER" \
      --cpu-shares=256 \
      --memory=1536m --memory-swap=1536m \
      --volume "$NIX_CI_STORE_VOLUME:/nix" \
      --volume "$NIX_CI_PROJECT_DIR:/workspace:ro" \
      --volume "$NIX_CI_STATE:/ci" \
      --env ORANC_USERNAME \
      --env ORANC_PASSWORD \
      --env ORANC_SIGNING_KEY \
      -- sleep infinity >/dev/null
  docker exec -i \
    --env GROUP_NAME="$group_name" \
    "$NIX_CI_PUBLISHER" bash -euo pipefail >/dev/null <<'BASH'
export PATH="$(cat /ci/tools)/bin"
export PYTHONNOUSERSITE=1
extra_args=()
if [[ -n "${GROUP_NAME:-}" ]]; then
  extra_args+=(--group "$GROUP_NAME")
fi
nix-ci cache start --state /ci "${extra_args[@]}"
BASH
  publish_flag=true
}

cmd_run_stage1() {
  local publish_flag vm_groups has_vms
  start_publisher_if_enabled

  docker exec -i \
    --env PUBLISH_CACHE="$publish_flag" \
    "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
export PATH="$(cat /ci/tools)/bin"
export PYTHONNOUSERSITE=1
nix-ci run-groups --state /ci --mode non-vm --github-actions
nix-ci plan-vms --state /ci --output-json /ci/vm-plan.json
if [[ "$PUBLISH_CACHE" == true ]] && ! jq -e '.result == "success"' /ci/cache/status.json >/dev/null; then
  nix-ci cache checkpoint --state /ci --phase publish-dependencies --finish
fi
BASH

  if [[ "$publish_flag" == true ]]; then
    docker rm -f "$NIX_CI_PUBLISHER" >/dev/null 2>&1 || true
  fi

  vm_groups="$(jq -c '.uncachedGroups' "$NIX_CI_STATE/vm-plan.json")"
  has_vms="$(jq -r 'if (.uncachedGroups | length) > 0 then "true" else "false" end' "$NIX_CI_STATE/vm-plan.json")"

  rm -rf -- "$NIX_CI_STATE/transfer"
  mkdir -p "$NIX_CI_STATE/transfer"
  cp -R "$NIX_CI_INFRA_DIR" "$NIX_CI_STATE/transfer/infra"
  rm -rf -- "$NIX_CI_STATE/transfer/infra/ci/__pycache__"
  printf '%s\n' "${NIX_CI_INFRA_SHA:-}" > "$NIX_CI_STATE/transfer/infra-rev"
  cp "$NIX_CI_STATE/manifest.json" "$NIX_CI_STATE/transfer/manifest.json"
  cp "$NIX_CI_STATE/timings.jsonl" "$NIX_CI_STATE/transfer/timings.jsonl"
  if [[ -f "$NIX_CI_STATE/evaluation.jsonl" ]]; then
    cp "$NIX_CI_STATE/evaluation.jsonl" "$NIX_CI_STATE/transfer/evaluation.jsonl"
  fi
  if [[ -d "$NIX_CI_STATE/update" ]]; then
    cp -R "$NIX_CI_STATE/update" "$NIX_CI_STATE/transfer/update"
  fi

  {
    printf 'has-vms=%s\n' "$has_vms"
    printf 'vm-groups=%s\n' "$vm_groups"
  } >> "$GITHUB_OUTPUT"
}

cmd_prepare_exports() {
  python3 -IB "$NIX_CI_INFRA_DIR/ci" report run --state "$NIX_CI_STATE" --phase prepare-exports -- \
    docker exec -i "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
export PATH="$(cat /ci/tools)/bin"
export PYTHONNOUSERSITE=1
nix-ci prepare-exports --state /ci --project-dir /workspace
BASH
}

cmd_run_vm_group() {
  : "${GROUP_NAME:?GROUP_NAME is required for run-vm-group}"
  local publish_flag

  python3 -IB "$NIX_CI_INFRA_DIR/ci" report run --state "$NIX_CI_STATE" --phase "instantiate-${GROUP_NAME}" -- \
    docker exec -i \
      --env GROUP_NAME="$GROUP_NAME" \
      "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
export PATH="$(cat /ci/tools)/bin"
export PYTHONNOUSERSITE=1
nix-ci instantiate --state /ci --project-dir /workspace --group "$GROUP_NAME"
BASH

  start_publisher_if_enabled "$GROUP_NAME"

  docker exec -i \
    --env GROUP_NAME="$GROUP_NAME" \
    --env PUBLISH_CACHE="$publish_flag" \
    "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
export PATH="$(cat /ci/tools)/bin"
export PYTHONNOUSERSITE=1
nix-ci build --state /ci --group "$GROUP_NAME" --github-actions
find /build -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +
if [[ "$PUBLISH_CACHE" == true ]]; then
  nix-ci cache checkpoint --state /ci --phase "publish-${GROUP_NAME}" --finish
fi
BASH

  if [[ "$publish_flag" == true ]]; then
    docker rm -f "$NIX_CI_PUBLISHER" >/dev/null 2>&1 || true
  fi

  cp "$NIX_CI_STATE/timings.jsonl" "$NIX_CI_STATE/timings-${GROUP_NAME}.jsonl"
  printf 'timings-file=%s/timings-%s.jsonl\n' "$NIX_CI_STATE" "$GROUP_NAME" >> "$GITHUB_OUTPUT"
}

cmd_finalize_report() {
  local vm_groups_json="${VM_GROUPS_JSON:-[]}"
  local vm_timings_dir="${VM_TIMINGS_DIR:-}"
  local group_name timing_file
  local -a vm_groups=()
  local -a timing_files=()

  while IFS= read -r group_name; do
    if [[ -n "$group_name" ]]; then
      vm_groups+=("$group_name")
    fi
  done < <(jq -r '.[]' <<<"$vm_groups_json")

  if ((${#vm_groups[@]} > 0)); then
    if [[ -z "$vm_timings_dir" || ! -d "$vm_timings_dir" ]]; then
      printf 'Stage 2 VM timings directory not found: %s\n' "$vm_timings_dir" >&2
      exit 1
    fi
    for group_name in "${vm_groups[@]}"; do
      timing_file="$vm_timings_dir/timings-${group_name}.jsonl"
      if [[ ! -f "$timing_file" ]]; then
        printf 'Missing Stage 2 timings file for VM group %s: %s\n' "$group_name" "$timing_file" >&2
        exit 1
      fi
      timing_files+=("$timing_file")
    done
    python3 -IB "$NIX_CI_INFRA_DIR/ci" report --state "$NIX_CI_STATE" merge-timings --from "${timing_files[@]}"
  fi

  python3 -IB "$NIX_CI_INFRA_DIR/ci" report --state "$NIX_CI_STATE" verify
  if [[ "${INPUT_UPGRADE:-false}" == true ]]; then
    local summary
    summary="$(python3 -IB "$NIX_CI_INFRA_DIR/ci" report --state "$NIX_CI_STATE" summary)"
    printf '%s\n' "$summary"
    if ! printf '%s\n' "$summary" >> "$GITHUB_STEP_SUMMARY"; then
      printf '::warning::Could not append the verified results to the job summary\n'
    fi
  else
    python3 -IB "$NIX_CI_INFRA_DIR/ci" report --state "$NIX_CI_STATE" summary | tee -a "$GITHUB_STEP_SUMMARY"
  fi
}

cmd_exec_hook() {
  if [[ -z "${HOOK_COMMAND:-}" ]]; then
    return 0
  fi
  rm -f -- "$NIX_CI_STATE/hook-summary.md"
  printf '%s\n' "$HOOK_COMMAND" | docker exec -i \
    --env GITHUB_ACTOR \
    --env GITHUB_TOKEN \
    --env NIX_CI_COMMIT_SHA \
    --env NIX_CI_INFRA_SHA \
    --env NIX_CI_GIT_REMOTE \
    --env NIX_CI_DEFAULT_BRANCH \
    --env GITHUB_STEP_SUMMARY=/ci/hook-summary.md \
    "$NIX_CI_CONTAINER" \
    bash -euo pipefail -c 'export PATH="$(cat /ci/tools)/bin:$PATH" PYTHONNOUSERSITE=1; exec bash -euo pipefail -s'
  if [[ -f "$NIX_CI_STATE/hook-summary.md" ]]; then
    cat "$NIX_CI_STATE/hook-summary.md" >> "$GITHUB_STEP_SUMMARY"
    rm -f -- "$NIX_CI_STATE/hook-summary.md"
  fi
}

cmd_merge_candidate() {
  local -a args=()
  if [[ "${INPUT_UPGRADE:-false}" == true ]]; then
    args+=(--timings "$NIX_CI_STATE/timings.jsonl")
  fi
  python3 -IB "$NIX_CI_INFRA_DIR/ci" update \
    --state "$NIX_CI_STATE/update" \
    --project-dir "$NIX_CI_PROJECT_DIR" \
    merge "${args[@]}"
}

cmd_export_job() {
  local job_name="${INPUT_EXPORT_JOB:-}"
  local artifact_name="${INPUT_EXPORT_ARTIFACT_NAME:-release-export}"
  if [[ -z "$job_name" ]]; then
    return 0
  fi
  if [[ "$job_name" == */* || "$job_name" == "." || "$job_name" == ".." ]]; then
    printf 'Invalid export-job name: %s\n' "$job_name" >&2
    exit 1
  fi
  local host_uid host_gid
  host_uid="$(id -u)"
  host_gid="$(id -g)"
  docker exec -i \
    --env EXPORT_JOB_NAME="$job_name" \
    --env HOST_UID="$host_uid" \
    --env HOST_GID="$host_gid" \
    "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
target="/ci/jobs/$EXPORT_JOB_NAME"
if [[ ! -e "$target" ]]; then
  printf 'Exported job output not found at %s (available jobs: %s)\n' \
    "$target" "$(ls -1 /ci/jobs 2>/dev/null | tr '\n' ' ' || true)" >&2
  exit 1
fi
rm -rf /ci/export-out
mkdir -p /ci/export-out
if [[ -d "$target" ]]; then
  cp -RL "$target/." /ci/export-out/
else
  cp -L "$target" "/ci/export-out/$EXPORT_JOB_NAME"
fi
chmod -R u+rwX,go+rX /ci/export-out
chown -R "$HOST_UID:$HOST_GID" /ci/export-out
BASH
  {
    printf 'export-path=%s/export-out\n' "$NIX_CI_STATE"
    printf 'exported-artifact=%s\n' "$artifact_name"
  } >> "$GITHUB_OUTPUT"
}

cmd_teardown() {
  local state="${NIX_CI_STATE:-}"
  local render_mode="${RENDER_SUMMARY:-always}"
  local job_status="${JOB_STATUS:-failure}"
  local container_pid
  if [[ -z "$state" || ! -d "$state" ]]; then
    return 0
  fi
  if [[ -n "${NIX_CI_PUBLISHER:-}" ]] && docker inspect "$NIX_CI_PUBLISHER" >/dev/null 2>&1; then
    docker exec "$NIX_CI_PUBLISHER" bash -euo pipefail -c \
      'export PATH="$(cat /ci/tools)/bin" PYTHONNOUSERSITE=1; nix-ci cache stop --state /ci' || true
    docker rm -f "$NIX_CI_PUBLISHER" >/dev/null 2>&1 || true
  fi
  rm -f -- "$state/oranc.netrc"
  touch "$state/monitor.stop"
  if [[ -f "$state/monitor.pid" ]]; then
    local monitor_pid
    monitor_pid="$(cat "$state/monitor.pid")"
    for ((attempt=0; attempt<50; attempt++)); do
      if ! kill -0 "$monitor_pid" 2>/dev/null; then
        break
      fi
      sleep 0.1
    done
  fi
  if [[ -n "${NIX_CI_CONTAINER:-}" ]] && container_pid="$(docker inspect --format '{{.State.Pid}}' "$NIX_CI_CONTAINER" 2>/dev/null)"; then
    python3 -IB "$NIX_CI_INFRA_DIR/ci" report sample --state "$state" --container-pid "$container_pid" || true
    docker inspect --format '{{json .State}}' "$NIX_CI_CONTAINER" || true
  fi
  if [[ -f "$state/started" ]]; then
    sudo journalctl -k --since "$(cat "$state/started")" --utc --no-pager -o short-iso \
      --grep='(?i)out of memory|killed process|oom' 2>&1 | tee "$state/oom-kernel.log" > /dev/null || true
    sudo journalctl -u systemd-oomd --since "$(cat "$state/started")" --utc --no-pager -o short-iso \
      2>&1 | tee "$state/oom-userspace.log" > /dev/null || true
  fi
  if [[ "$render_mode" == "always" || ( "$render_mode" == "on-failure" && "$job_status" != "success" ) ]]; then
    python3 -IB "$NIX_CI_INFRA_DIR/ci" report summary --state "$state" | tee -a "$GITHUB_STEP_SUMMARY" || true
  fi
  if [[ -f "$state/swap" ]]; then
    if swapon --show=NAME --noheadings 2>/dev/null | grep -Fxq "$state/swap"; then
      sudo swapoff "$state/swap" || true
    fi
    sudo rm -f -- "$state/swap" || true
  fi
  if [[ -n "${NIX_CI_CONTAINER:-}" ]]; then
    docker rm -f "$NIX_CI_CONTAINER" >/dev/null 2>&1 || true
  fi
  if [[ -n "${NIX_CI_STORE_VOLUME:-}" ]]; then
    docker volume rm -f "$NIX_CI_STORE_VOLUME" >/dev/null 2>&1 || true
  fi

  local diag="$state/diagnostics" rel oom_file dir_name
  rm -rf -- "$diag"
  mkdir -p "$diag"
  for rel in \
    manifest.json \
    timings.jsonl \
    evaluation.jsonl \
    publication-paths.jsonl \
    published-paths.json \
    private-published-paths.json \
    publisher.log \
    resources.jsonl \
    monitor.log \
    oranc.log; do
    if [[ -f "$state/$rel" ]]; then
      cp -a "$state/$rel" "$diag/$rel"
    fi
  done
  for oom_file in "$state"/oom-*.log; do
    if [[ -f "$oom_file" ]]; then
      cp -a "$oom_file" "$diag/"
    fi
  done
  if [[ -f "$state/cache/status.json" ]]; then
    mkdir -p "$diag/cache"
    cp -a "$state/cache/status.json" "$diag/cache/status.json"
  fi
  for dir_name in vm logs update; do
    if [[ -d "$state/$dir_name" ]] && [[ -n "$(ls -A "$state/$dir_name" 2>/dev/null)" ]]; then
      cp -a "$state/$dir_name" "$diag/$dir_name"
    fi
  done
}

subcommand="${1:-}"
shift || true
case "$subcommand" in
  resolve-names) cmd_resolve_names "$@" ;;
  init) cmd_init "$@" ;;
  sync-infra) cmd_sync_infra "$@" ;;
  prepare-host) cmd_prepare_host "$@" ;;
  export-oranc) cmd_export_oranc "$@" ;;
  start-runtime) cmd_start_runtime "$@" ;;
  run-stage1) cmd_run_stage1 "$@" ;;
  run-vm-group) cmd_run_vm_group "$@" ;;
  finalize-report) cmd_finalize_report "$@" ;;
  exec-hook) cmd_exec_hook "$@" ;;
  merge-candidate) cmd_merge_candidate "$@" ;;
  export-job) cmd_export_job "$@" ;;
  teardown) cmd_teardown "$@" ;;
  *)
    printf 'Unknown runner.sh subcommand: %s\n' "$subcommand" >&2
    exit 2
    ;;
esac
