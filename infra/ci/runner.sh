#!/usr/bin/env bash
# nix-ci-runner-v2
# Host and container lifecycle subcommands for 3-stage distributed verify and update workflows.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
INFRA_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
NIX_DEFAULT_IMAGE="docker.io/nixos/nix@sha256:53b5ec518b696373829ea305c3c07a8c870113e44648c88ec484ef078550fd4f"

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
  run_tag="${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
  state="${RUNNER_TEMP}/nix-ci-${run_tag}"
  build_tmp="${RUNNER_TEMP}/nix-build-${run_tag}"
  oranc_cache="${RUNNER_TEMP}/nix-ci-oranc-cache"
  container_name="nix-ci-${run_tag}"
  publisher_name="nix-ci-publisher-${run_tag}"
  store_volume="nix-ci-store-${run_tag}"
  infra_sha="$(git -C "$INFRA_DIR" rev-parse HEAD 2>/dev/null || true)"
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
system-features = nixos-test benchmark big-parallel kvm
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
    if [[ -d "$transfer_dir/delta" ]]; then
      mv "$transfer_dir/delta" "$state/delta"
    fi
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
    printf 'NIX_CI_COMMIT_SHA=%s\n' "$commit_sha" >> "$GITHUB_ENV"
    printf 'commit-sha=%s\n' "$commit_sha" >> "$GITHUB_OUTPUT"
    return 0
  fi

  changed=true
  if [[ "$update_mode" == true ]]; then
    : "${INPUT_LANE:?INPUT_LANE is required for init --update}"
    local update_state host_uid host_gid base_sha lane_scope
    update_state="$state/update"
    rm -rf -- "$update_state"
    mkdir -p "$update_state"
    host_uid="$(id -u)"
    host_gid="$(id -g)"
    INPUT_LANE="$INPUT_LANE" \
    HOST_UID="$host_uid" \
    HOST_GID="$host_gid" \
      bash "$INFRA_DIR/ci/container.sh" --rm -i \
        --volume "$project_dir:/workspace" \
        --volume "$state:/ci:ro" \
        --volume "$update_state:/candidate" \
        --env INPUT_LANE \
        --env HOST_UID \
        --env HOST_GID \
        --env GITHUB_RUN_ID \
        --env GITHUB_RUN_ATTEMPT \
        -- bash -euo pipefail <<'BASH'
trap 'chown -R "$HOST_UID:$HOST_GID" /workspace /candidate' EXIT
case "$(uname -m)" in
  x86_64) system="x86_64-linux" ;;
  aarch64|arm64) system="aarch64-linux" ;;
  *) system="$(nix eval --impure --raw --expr builtins.currentSystem)" ;;
esac
if [[ -e /workspace/.git ]]; then
  flake_ref="git+file:///workspace"
else
  flake_ref="path:/workspace"
fi
tools_root="$(nix build --no-update-lock-file --no-link --print-out-paths "${flake_ref}#lib.ci.tools.${system}.ci-tools")"
"$tools_root/bin/nix-ci" update \
  --state /candidate \
  --project-dir /workspace \
  prepare \
  --update-locks \
  --lane "$INPUT_LANE"
BASH
    if [[ -f "$update_state/update.json" ]]; then
      changed=true
      commit_sha="$(jq -er '.head' "$update_state/update.json")"
      base_sha="$(jq -er '.base' "$update_state/update.json")"
      lane_scope="$(jq -er '.scope' "$update_state/update.json")"
      if [[ ! -f "$update_state/candidate.bundle" ]]; then
        git -C "$project_dir" bundle create "$update_state/candidate.bundle" "${base_sha}..HEAD" >/dev/null
      fi
      git -C "$project_dir" bundle verify "$update_state/candidate.bundle" >/dev/null
      {
        printf 'INPUT_SCOPE=%s\n' "$lane_scope"
        printf 'NIX_CI_COMMIT_SHA=%s\n' "$commit_sha"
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

  local container_pid oranc_root locked_infra_rev
  local -a extra_docker_args=()
  date -u +%FT%TZ > "$NIX_CI_STATE/started"

  if [[ "$need_kvm" == true ]]; then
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
    sudo modprobe kvm
    test -c /dev/kvm
    sudo chmod 666 /dev/kvm
    extra_docker_args+=(--device /dev/kvm)
  fi

  docker volume create "$NIX_CI_STORE_VOLUME" >/dev/null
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
  env -u RUNNER_TRACKING_ID setsid python3 -I "$NIX_CI_INFRA_DIR/ci" report monitor \
    --state "$NIX_CI_STATE" \
    --container-pid "$container_pid" \
    > "$NIX_CI_STATE/monitor.log" 2>&1 < /dev/null &
  printf '%s\n' "$!" > "$NIX_CI_STATE/monitor.pid"

  docker exec -i "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
case "$(uname -m)" in
  x86_64) system="x86_64-linux" ;;
  aarch64|arm64) system="aarch64-linux" ;;
  *) system="$(nix eval --impure --raw --expr builtins.currentSystem)" ;;
esac
if [[ -e /workspace/.git ]]; then
  flake_ref="git+file:///workspace"
else
  flake_ref="path:/workspace"
fi
nix eval --no-update-lock-file --raw "${flake_ref}#lib.ci.tools.${system}.oranc.outPath" > /ci/oranc-root
nix eval --no-update-lock-file --raw "${flake_ref}#lib.ci.metadata.infraRev" \
  --apply 'rev: if rev == null then "" else rev' > /ci/infra-rev
BASH

  locked_infra_rev="$(cat "$NIX_CI_STATE/infra-rev")"
  if [[ -n "$locked_infra_rev" ]]; then
    printf 'NIX_CI_INFRA_SHA=%s\n' "$locked_infra_rev" >> "$GITHUB_ENV"
  fi

  oranc_root="$(cat "$NIX_CI_STATE/oranc-root")"
  printf 'oranc-key=oranc-%s\n' "${oranc_root##*/}" >> "$GITHUB_OUTPUT"
}

cmd_bootstrap_oranc() {
  python3 -I "$NIX_CI_INFRA_DIR/ci" report run --state "$NIX_CI_STATE" --phase oranc -- \
    docker exec -i "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
case "$(uname -m)" in
  x86_64) system="x86_64-linux" ;;
  aarch64|arm64) system="aarch64-linux" ;;
  *) system="$(nix eval --impure --raw --expr builtins.currentSystem)" ;;
esac
if [[ -e /workspace/.git ]]; then
  flake_ref="git+file:///workspace"
else
  flake_ref="path:/workspace"
fi
expected_oranc="$(cat /ci/oranc-root)"
if compgen -G '/oranc-cache/*.narinfo' > /dev/null; then
  if ! nix copy --from file:///oranc-cache --no-check-sigs "$expected_oranc"; then
    echo '::warning::Unable to import the oranc cache; continuing with normal Nix build.'
  fi
fi
oranc_root="$(nix build --no-update-lock-file --no-link --print-out-paths "${flake_ref}#lib.ci.tools.${system}.oranc")"
printf '%s\n' "$oranc_root" > /ci/oranc-root
printf '%s\n' "$oranc_root/bin/oranc" > /ci/oranc
nix path-info --closure-size "$oranc_root" > /ci/oranc-size
BASH
}

cmd_export_oranc() {
  local closure_bytes host_uid host_gid archive_bytes
  read -r _ closure_bytes < "$NIX_CI_STATE/oranc-size"
  if (( closure_bytes > ORANC_CACHE_MAX_BYTES )); then
    echo 'skip-reason=Runtime closure exceeds the size limit' >> "$GITHUB_OUTPUT"
    return 0
  fi
  host_uid="$(id -u)"
  host_gid="$(id -g)"
  docker exec -i \
    --env HOST_UID="$host_uid" \
    --env HOST_GID="$host_gid" \
    "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
rm -rf /oranc-cache/*
nix copy --to "file:///oranc-cache?compression=none" "$(cat /ci/oranc-root)"
chown -R "$HOST_UID:$HOST_GID" /oranc-cache
BASH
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
  python3 -I "$NIX_CI_INFRA_DIR/ci" report run --state "$NIX_CI_STATE" --phase tools -- \
    docker exec -i "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
case "$(uname -m)" in
  x86_64) system="x86_64-linux" ;;
  aarch64|arm64) system="aarch64-linux" ;;
  *) system="$(nix eval --impure --raw --expr builtins.currentSystem)" ;;
esac
if [[ -e /workspace/.git ]]; then
  flake_ref="git+file:///workspace"
else
  flake_ref="path:/workspace"
fi
tools_root="$(nix build --no-update-lock-file --no-link --print-out-paths "${flake_ref}#lib.ci.tools.${system}.ci-tools")"
printf '%s\n' "$tools_root" > /ci/tools
export PATH="$tools_root/bin"
export PYTHONNOUSERSITE=1

RUST_LOG=oranc=info,oranc::registry=debug \
  "$(cat /ci/oranc)" server --listen 127.0.0.2:37515 < /dev/null 2>&1 | \
  python3 -u -c '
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
    "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
export PATH="$(cat /ci/tools)/bin"
export PYTHONNOUSERSITE=1
eval_args=(--project-dir /workspace --state /ci)
if [[ -n "${INPUT_SCOPE:-}" ]]; then
  eval_args+=(--scope "$INPUT_SCOPE")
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
  local read_only=false
  local skip_initialize=false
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
      *)
        printf 'Unknown setup-cache flag: %s\n' "$1" >&2
        exit 2
        ;;
    esac
  done

  local signing_key="" cache_mode publish_flag=false
  if [[ "$read_only" != true ]]; then
    signing_key="$(effective_signing_key)"
  fi
  cache_mode="$(jq -r '.cache.mode // "none"' "$NIX_CI_STATE/manifest.json")"

  if [[ -n "$signing_key" && "$cache_mode" != "none" ]]; then
    publish_flag=true
    ORANC_SIGNING_KEY="$signing_key" \
    SKIP_INITIALIZE="$skip_initialize" \
      bash "$NIX_CI_INFRA_DIR/ci/container.sh" --rm -i \
        --volume "$NIX_CI_STORE_VOLUME:/nix:ro" \
        --volume "$NIX_CI_PROJECT_DIR:/workspace:ro" \
        --volume "$NIX_CI_STATE:/ci:ro" \
        --env ORANC_USERNAME \
        --env ORANC_PASSWORD \
        --env ORANC_SIGNING_KEY \
        --env SKIP_INITIALIZE \
        -- bash -euo pipefail <<'BASH'
export PATH="$(cat /ci/tools)/bin"
export PYTHONNOUSERSITE=1
expected="$(jq -r '.cache.publicKey' /ci/manifest.json)"
actual="$(printf '%s' "$ORANC_SIGNING_KEY" | nix key convert-secret-to-public)"
if [[ "$actual" != "$expected" ]]; then
  echo 'NIX_CACHE_SIGNING_KEY does not match the declared cache public key.' >&2
  exit 1
fi
if [[ "$SKIP_INITIALIZE" != true ]]; then
  repository="$(jq -r '.cache.repository' /ci/manifest.json)"
  registry="$(jq -r '.cache.registry // "ghcr.io"' /ci/manifest.json)"
  timeout 60 "$(cat /ci/oranc)" push --registry "$registry" --repository "$repository" --parallel 1 initialize --priority 41
fi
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

start_publisher_if_enabled() {
  local signing_key cache_mode
  signing_key="$(effective_signing_key)"
  cache_mode="$(jq -r '.cache.mode // "none"' "$NIX_CI_STATE/manifest.json")"
  if [[ -z "$signing_key" || "$cache_mode" != "incremental" ]]; then
    printf 'false'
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
  docker exec "$NIX_CI_PUBLISHER" bash -euo pipefail -c \
    'export PATH="$(cat /ci/tools)/bin" PYTHONNOUSERSITE=1; nix-ci cache start --state /ci'
  printf 'true'
}

cmd_run_stage1() {
  local publish_flag vm_groups has_vms need_exports host_uid host_gid
  publish_flag="$(start_publisher_if_enabled)"

  docker exec -i \
    --env PUBLISH_CACHE="$publish_flag" \
    "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
export PATH="$(cat /ci/tools)/bin"
export PYTHONNOUSERSITE=1
extra_args=(--mode non-vm --build-tmp /build --github-actions)
if [[ "$PUBLISH_CACHE" == true ]]; then
  extra_args+=(--publish)
fi
nix-ci run-groups --state /ci "${extra_args[@]}"
BASH

  if [[ "$publish_flag" == true ]]; then
    docker rm -f "$NIX_CI_PUBLISHER" >/dev/null 2>&1 || true
  fi

  docker exec -i "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
export PATH="$(cat /ci/tools)/bin"
export PYTHONNOUSERSITE=1
nix-ci plan-vms --state /ci --output-json /ci/vm-plan.json
BASH

  vm_groups="$(jq -c '.uncachedGroups' "$NIX_CI_STATE/vm-plan.json")"
  has_vms="$(jq -r 'if (.uncachedGroups | length) > 0 then "true" else "false" end' "$NIX_CI_STATE/vm-plan.json")"
  need_exports="${NEED_EXPORTS:-false}"

  if [[ "$has_vms" == true || "$need_exports" == true ]]; then
    host_uid="$(id -u)"
    host_gid="$(id -g)"
    python3 -I "$NIX_CI_INFRA_DIR/ci" report run --state "$NIX_CI_STATE" --phase export-delta -- \
      docker exec -i \
        --env NEED_EXPORTS="$need_exports" \
        --env HOST_UID="$host_uid" \
        --env HOST_GID="$host_gid" \
        "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
export PATH="$(cat /ci/tools)/bin"
export PYTHONNOUSERSITE=1
delta_args=(--state /ci --dest /ci/delta)
while IFS= read -r group_name; do
  if [[ -n "$group_name" ]]; then
    delta_args+=(--include-group "$group_name")
  fi
done < <(jq -r '.uncachedGroups[]' /ci/vm-plan.json)
if [[ "$NEED_EXPORTS" == true ]]; then
  delta_args+=(--include-exports)
fi
nix-ci cache export-delta "${delta_args[@]}"
chown -R "$HOST_UID:$HOST_GID" /ci/delta
BASH
  fi

  rm -rf -- "$NIX_CI_STATE/transfer"
  mkdir -p "$NIX_CI_STATE/transfer"
  cp "$NIX_CI_STATE/manifest.json" "$NIX_CI_STATE/transfer/manifest.json"
  cp "$NIX_CI_STATE/timings.jsonl" "$NIX_CI_STATE/transfer/timings.jsonl"
  if [[ -f "$NIX_CI_STATE/evaluation.jsonl" ]]; then
    cp "$NIX_CI_STATE/evaluation.jsonl" "$NIX_CI_STATE/transfer/evaluation.jsonl"
  fi
  if [[ -d "$NIX_CI_STATE/update" ]]; then
    cp -R "$NIX_CI_STATE/update" "$NIX_CI_STATE/transfer/update"
  fi
  if [[ -d "$NIX_CI_STATE/delta" ]]; then
    mv "$NIX_CI_STATE/delta" "$NIX_CI_STATE/transfer/delta"
  fi

  {
    printf 'has-vms=%s\n' "$has_vms"
    printf 'vm-groups=%s\n' "$vm_groups"
  } >> "$GITHUB_OUTPUT"
}

cmd_import_delta() {
  if [[ ! -f "$NIX_CI_STATE/delta/delta-manifest.json" ]]; then
    printf 'Expected delta-manifest.json not found under %s/delta\n' "$NIX_CI_STATE" >&2
    exit 1
  fi
  python3 -I "$NIX_CI_INFRA_DIR/ci" report run --state "$NIX_CI_STATE" --phase import-delta -- \
    docker exec -i "$NIX_CI_CONTAINER" bash -euo pipefail <<'BASH'
export PATH="$(cat /ci/tools)/bin"
export PYTHONNOUSERSITE=1
nix-ci cache import-delta --state /ci --src /ci/delta
BASH
  rm -rf -- "$NIX_CI_STATE/delta"
}

cmd_run_vm_group() {
  : "${GROUP_NAME:?GROUP_NAME is required for run-vm-group}"
  local publish_flag
  publish_flag="$(start_publisher_if_enabled)"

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
    python3 -I "$NIX_CI_INFRA_DIR/ci" report --state "$NIX_CI_STATE" merge-timings --from "${timing_files[@]}"
  fi

  python3 -I "$NIX_CI_INFRA_DIR/ci" report --state "$NIX_CI_STATE" verify
  python3 -I "$NIX_CI_INFRA_DIR/ci" report --state "$NIX_CI_STATE" summary | tee -a "$GITHUB_STEP_SUMMARY"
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
  if command -v gh >/dev/null 2>&1; then
    python3 -I "$NIX_CI_INFRA_DIR/ci" update \
      --state "$NIX_CI_STATE/update" \
      --project-dir "$NIX_CI_PROJECT_DIR" \
      merge
    return 0
  fi

  local host_uid host_gid rc=0
  local -a store_args=()
  host_uid="$(id -u)"
  host_gid="$(id -g)"
  rm -f -- "$NIX_CI_STATE/merge-github-output" "$NIX_CI_STATE/merge-step-summary.md"
  if docker volume inspect "$NIX_CI_STORE_VOLUME" >/dev/null 2>&1; then
    store_args+=(--volume "$NIX_CI_STORE_VOLUME:/nix:ro")
  fi
  if ! HOST_UID="$host_uid" \
    HOST_GID="$host_gid" \
    bash "$NIX_CI_INFRA_DIR/ci/container.sh" --rm -i \
      "${store_args[@]}" \
      --volume "$NIX_CI_PROJECT_DIR:/workspace" \
      --volume "$NIX_CI_STATE:/ci" \
      --env GH_TOKEN \
      --env GITHUB_REPOSITORY \
      --env GITHUB_SERVER_URL \
      --env GITHUB_RUN_ID \
      --env NIX_CI_DEFAULT_BRANCH \
      --env GITHUB_OUTPUT=/ci/merge-github-output \
      --env GITHUB_STEP_SUMMARY=/ci/merge-step-summary.md \
      --env HOST_UID \
      --env HOST_GID \
      -- bash -euo pipefail <<'BASH'
trap 'chown -R "$HOST_UID:$HOST_GID" /workspace /ci/update; chown "$HOST_UID:$HOST_GID" /ci/merge-github-output /ci/merge-step-summary.md 2>/dev/null || true' EXIT
if [[ -f /ci/tools && -x "$(cat /ci/tools)/bin/nix-ci" ]]; then
  "$(cat /ci/tools)/bin/nix-ci" update --state /ci/update --project-dir /workspace merge
else
  case "$(uname -m)" in
    x86_64) system="x86_64-linux" ;;
    aarch64|arm64) system="aarch64-linux" ;;
    *) system="$(nix eval --impure --raw --expr builtins.currentSystem)" ;;
  esac
  flake_ref="git+file:///workspace"
  tools_root="$(nix build --no-update-lock-file --no-link --print-out-paths "${flake_ref}#lib.ci.tools.${system}.ci-tools")"
  "$tools_root/bin/nix-ci" update --state /ci/update --project-dir /workspace merge
fi
BASH
  then
    rc=$?
  fi
  if [[ -f "$NIX_CI_STATE/merge-github-output" ]]; then
    cat "$NIX_CI_STATE/merge-github-output" >> "$GITHUB_OUTPUT"
  fi
  if [[ -f "$NIX_CI_STATE/merge-step-summary.md" ]]; then
    cat "$NIX_CI_STATE/merge-step-summary.md" >> "$GITHUB_STEP_SUMMARY"
  fi
  return "$rc"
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
    python3 -I "$NIX_CI_INFRA_DIR/ci" report sample --state "$state" --container-pid "$container_pid" || true
    docker inspect --format '{{json .State}}' "$NIX_CI_CONTAINER" || true
  fi
  if [[ -f "$state/started" ]]; then
    sudo journalctl -k --since "$(cat "$state/started")" --utc --no-pager -o short-iso \
      --grep='(?i)out of memory|killed process|oom' 2>&1 | tee "$state/oom-kernel.log" > /dev/null || true
    sudo journalctl -u systemd-oomd --since "$(cat "$state/started")" --utc --no-pager -o short-iso \
      2>&1 | tee "$state/oom-userspace.log" > /dev/null || true
  fi
  if [[ "$render_mode" == "always" || ( "$render_mode" == "on-failure" && "$job_status" != "success" ) ]]; then
    python3 -I "$NIX_CI_INFRA_DIR/ci" report summary --state "$state" | tee -a "$GITHUB_STEP_SUMMARY" || true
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
}

subcommand="${1:-}"
shift || true
case "$subcommand" in
  resolve-names) cmd_resolve_names "$@" ;;
  init) cmd_init "$@" ;;
  prepare-host) cmd_prepare_host "$@" ;;
  bootstrap-oranc) cmd_bootstrap_oranc "$@" ;;
  export-oranc) cmd_export_oranc "$@" ;;
  start-tools-and-proxy) cmd_start_tools_and_proxy "$@" ;;
  evaluate-manifest) cmd_evaluate_manifest "$@" ;;
  setup-cache) cmd_setup_cache "$@" ;;
  run-stage1) cmd_run_stage1 "$@" ;;
  import-delta) cmd_import_delta "$@" ;;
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
