#!/usr/bin/env python3
"""Classify store paths via local Ed25519 signature provenance and publish signed OCI caches."""

import base64
import fcntl
from functools import cache
import hashlib
import heapq
import json
import netrc
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from urllib.error import HTTPError
import urllib.parse
import urllib.request
import uuid

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

try:
    from .build import link_job_outputs, valid_paths
    from .report import has_manifest, load_manifest, record
except ImportError:
    from build import link_job_outputs, valid_paths
    from report import has_manifest, load_manifest, record


UPLOAD_PARALLEL = 4
BACKGROUND_BATCH = 16
DRAIN_BATCH = 64
PUSH_TIMEOUT_SECONDS = 1800
NIX32_ALPHABET = "0123456789abcdfghijklmnpqrsvwxyz"


def output(command, **kwargs):
    return subprocess.check_output(command, text=True, **kwargs).strip()


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream)
            stream.write("\n")
            stream.flush()
            temporary.chmod(0o644)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def store_root(path):
    return "/".join(str(path).split("/")[:4])


def parse_trusted_public_keys(keys):
    parsed = {}
    for entry in keys or []:
        entry = entry.strip()
        if not entry or ":" not in entry:
            continue
        name, raw_b64 = entry.split(":", 1)
        try:
            parsed[name] = Ed25519PublicKey.from_public_bytes(base64.b64decode(raw_b64))
        except Exception as error:
            raise ValueError(f"Invalid Ed25519 trusted-public-key '{entry}': {error}") from error
    return parsed


def normalize_nar_hash(nar_hash):
    if not isinstance(nar_hash, str) or not nar_hash:
        raise ValueError("missing narHash")
    if nar_hash.startswith("sha256:") and len(nar_hash) == 59:
        return nar_hash
    if nar_hash.startswith("sha256-"):
        raw = base64.b64decode(nar_hash.removeprefix("sha256-"))
        if len(raw) != 32:
            raise ValueError(f"unexpected sha256 byte length {len(raw)}")
        chars = []
        for idx in range(51, -1, -1):
            bit = idx * 5
            byte_idx, bit_offset = bit // 8, bit % 8
            val = (raw[byte_idx] >> bit_offset) | (
                0 if byte_idx >= 31 else (raw[byte_idx + 1] << (8 - bit_offset))
            )
            chars.append(NIX32_ALPHABET[val & 0x1F])
        return "sha256:" + "".join(chars)
    raise ValueError(f"unsupported narHash format: {nar_hash!r}")


def classify_path_info_signature(store_path, info, trusted_keys):
    """Classify path-info entry as ('VALID', signer), ('UNTRUSTED', None), or ('MALFORMED', reason)."""
    if not isinstance(info, dict):
        return ("MALFORMED", "entry is not an object")
    try:
        nar_hash = normalize_nar_hash(info.get("narHash"))
    except Exception as error:
        return ("MALFORMED", str(error))
    nar_size = info.get("narSize")
    if not isinstance(nar_size, int) or nar_size < 0:
        return ("MALFORMED", "missing numeric narSize")

    store_dir = info.get("storeDir") or ("/" + "/".join(store_path.lstrip("/").split("/")[:-1]))
    raw_refs = info.get("references") or []
    full_refs = ",".join(
        sorted(ref if ref.startswith("/") else f"{store_dir}/{ref}" for ref in raw_refs)
    )
    fingerprint = f"1;{store_path};{nar_hash};{nar_size};{full_refs}".encode("ascii")

    for sig in info.get("signatures") or []:
        if not isinstance(sig, str) or ":" not in sig:
            continue
        signer_name, sig_b64 = sig.split(":", 1)
        public_key = trusted_keys.get(signer_name)
        if public_key is None:
            continue
        try:
            public_key.verify(base64.b64decode(sig_b64), fingerprint)
            return ("VALID", signer_name)
        except (InvalidSignature, ValueError):
            continue
    return ("UNTRUSTED", None)


def derivation_allows_substitutes(node):
    structured = node.get("structuredAttrs")
    if isinstance(structured, dict) and "allowSubstitutes" in structured:
        return bool(structured["allowSubstitutes"])
    env = node.get("env") or {}
    if "allowSubstitutes" in env:
        return env["allowSubstitutes"] not in ("", "0", "false")
    return True


def derivation_prefers_local_build(node):
    structured = node.get("structuredAttrs")
    if isinstance(structured, dict) and "preferLocalBuild" in structured:
        return bool(structured["preferLocalBuild"])
    env = node.get("env") or {}
    if "preferLocalBuild" in env:
        return env["preferLocalBuild"] not in ("", "0", "false")
    return False


def derivation_system_features(node):
    structured = node.get("structuredAttrs")
    if isinstance(structured, dict) and "requiredSystemFeatures" in structured:
        features = structured["requiredSystemFeatures"] or []
        return set(features.split() if isinstance(features, str) else features)
    env = node.get("env") or {}
    return set((env.get("requiredSystemFeatures") or "").split())


def prepare_inventory(manifest_or_policy):
    roots = manifest_or_policy.get("roots") or []
    cache_cfg = manifest_or_policy.get("cache") or manifest_or_policy
    excluded_paths = cache_cfg.get("excludedPaths") or []
    excluded_drvs = cache_cfg.get("excludedDerivations") or []
    bundles_list = cache_cfg.get("bundles") or []

    graph = (
        json.loads(output(["nix", "derivation", "show", "--recursive", *roots]))["derivations"]
        if roots
        else {}
    )
    excluded = {store_root(path) for path in excluded_paths}
    if bundles_list:
        bundles = json.loads(
            output(["nix", "derivation", "show", "--recursive", *bundles_list])
        )["derivations"]
        restricted = {Path(drv).name for drv in excluded_drvs}

        @cache
        def embeds_restricted(drv):
            node = bundles[drv]
            return (
                drv in restricted
                or any("/nix/store/" + path in excluded for path in node["inputs"]["srcs"])
                or any(embeds_restricted(parent) for parent in node["inputs"]["drvs"])
            )

        excluded.update(
            "/nix/store/" + value["path"]
            for drv, node in bundles.items()
            if embeds_restricted(drv)
            for value in node["outputs"].values()
            if value.get("path")
        )
    root_drvs = {Path(drv).name for drv in roots}
    substitutable_drvs = []
    outputs = set()
    for drv, node in graph.items():
        if not derivation_allows_substitutes(node) or derivation_prefers_local_build(node):
            continue
        if drv not in root_drvs and "kvm" in derivation_system_features(node):
            continue
        drv_outputs = {
            "/nix/store/" + value["path"]
            for value in node["outputs"].values()
            if value.get("path")
        }
        if drv_outputs:
            substitutable_drvs.append(drv)
            outputs.update(drv_outputs)
    return {
        "derivations": sorted(substitutable_drvs),
        "outputs": sorted(outputs),
        "excluded": sorted(excluded),
    }


def path_info(paths):
    if not paths:
        return {}
    return json.loads(
        output(
            ["nix", "path-info", "--json", "--json-format", "1", "--stdin"],
            input="".join(path + "\n" for path in sorted(paths)),
        )
    )


class Publisher:
    def __init__(self, state, configuration):
        self.state = Path(state)
        self.configuration = configuration
        self.inventory = configuration["inventory"]
        self.outputs = set(self.inventory["outputs"])
        self.derivations = set(self.inventory["derivations"])
        self.excluded = set(self.inventory["excluded"])

        self.signing_key = os.environ["ORANC_SIGNING_KEY"].strip()
        actual = output(
            ["nix", "key", "convert-secret-to-public"],
            input=self.signing_key,
        )
        if actual != configuration["public_key"]:
            raise RuntimeError("ORANC_SIGNING_KEY does not match the declared cache public key")
        self.public_key = actual
        self.target_key_name = actual.split(":", 1)[0]

        trusted_list = list(configuration.get("trusted_public_keys") or [])
        if self.public_key not in trusted_list:
            trusted_list.append(self.public_key)
        self.trusted_keys = parse_trusted_public_keys(trusted_list)

        self.seen = set()
        self.pending = {}
        self.published = set()
        self.phase = "background"
        self.retry_failures = 0
        self.next_background_upload = 0.0

    def discover(self, paths):
        """Traverse runtime references up to excluded boundaries and classify local Ed25519 signatures."""
        frontier = set(paths) - self.seen
        infos = {}
        while frontier:
            batch = path_info(frontier)
            self.seen.update(batch)
            infos.update(batch)
            frontier = {
                reference
                for path, info in batch.items()
                if path not in self.excluded
                for reference in info["references"]
            } - self.seen
        if not infos:
            return

        excluded = set(infos) & self.excluded
        candidates = {p: i for p, i in infos.items() if p not in excluded}
        record(
            self.state,
            {
                "phase": self.phase,
                "stage": "selection",
                "paths": sorted(candidates),
                "excluded": sorted(excluded),
            },
            "publication-paths.jsonl",
        )

        upstream_hits = set()
        target_hits = set()
        newly_pending = {}

        for store_path, info in sorted(candidates.items()):
            sig_state, signer_name = classify_path_info_signature(
                store_path, info, self.trusted_keys
            )
            if sig_state == "VALID":
                if signer_name == self.target_key_name:
                    target_hits.add(store_path)
                else:
                    upstream_hits.add(store_path)
            else:
                newly_pending[store_path] = info

        self.pending.update(newly_pending)
        record(
            self.state,
            {
                "kind": "publication",
                "phase": self.phase,
                "candidates": len(infos),
                "excluded": len(excluded),
                "upstreamHits": len(upstream_hits),
                "targetHits": len(target_hits),
                "pending": len(newly_pending),
                "narBytes": sum(info["narSize"] for info in newly_pending.values()),
            },
        )
        record(
            self.state,
            {
                "phase": self.phase,
                "stage": "upload",
                "upstreamHits": sorted(upstream_hits),
                "targetHits": sorted(target_hits),
                "pending": {path: info["narSize"] for path, info in newly_pending.items()},
            },
            "publication-paths.jsonl",
        )

    def collect_queue(self):
        queue_dir = self.state / "cache" / "queue"
        if not queue_dir.exists():
            return
        paths = set()
        for event_file in sorted(queue_dir.glob("*.json")):
            event = json.loads(event_file.read_text())
            if Path(event["drv"]).name in self.derivations:
                paths.update(set(event["outputs"]) & self.outputs)
            event_file.unlink()
        self.discover(paths)

    def reconcile(self):
        self.discover(valid_paths(sorted(self.outputs - self.seen)))

    def upload(self, *, drain):
        settings = self.configuration
        command = [
            settings.get("oranc", "oranc"),
            "push",
            "--registry",
            settings["registry"],
            "--repository",
            settings["repository"],
            "--no-closure",
            "--already-signed",
            "--excluded-signing-key-pattern",
            "a^",
            "--zstd-level",
            "3",
            "--max-retry",
            "3",
        ]
        if settings.get("no_ssl"):
            command.append("--no-ssl")
        ordered = [
            path
            for path, _info in sorted(
                self.pending.items(),
                key=lambda item: (-item[1]["narSize"], item[0]),
            )
        ]
        if not ordered:
            return
        batch_size = DRAIN_BATCH if drain else BACKGROUND_BATCH
        batches = (
            [ordered[idx : idx + batch_size] for idx in range(0, len(ordered), batch_size)]
            if drain
            else [ordered[:batch_size]]
        )
        timeout = settings.get("push_timeout_seconds", PUSH_TIMEOUT_SECONDS)
        upload_env = os.environ | {"ORANC_SIGNING_KEY": self.signing_key}
        for batch in batches:
            parallel = max(1, min(UPLOAD_PARALLEL, len(batch)))
            nar_bytes = sum(self.pending[p]["narSize"] for p in batch)
            started = time.monotonic()
            try:
                result = subprocess.run(
                    [*command, "--parallel", str(parallel)],
                    input="".join(path + "\n" for path in batch),
                    text=True,
                    env=upload_env,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired as error:
                record(
                    self.state,
                    {
                        "kind": "cache-upload",
                        "phase": self.phase,
                        "paths": len(batch),
                        "narBytes": nar_bytes,
                        "seconds": time.monotonic() - started,
                        "returncode": 124,
                        "timedOut": True,
                    },
                )
                if drain:
                    raise TimeoutError(
                        f"oranc push timed out after {timeout}s ({len(batch)} paths)"
                    ) from error
                self.retry_failures += 1
                self.next_background_upload = time.monotonic() + min(
                    30.0, 2.0 ** self.retry_failures
                )
                return
            record(
                self.state,
                {
                    "kind": "cache-upload",
                    "phase": self.phase,
                    "paths": len(batch),
                    "narBytes": nar_bytes,
                    "seconds": time.monotonic() - started,
                    "returncode": result.returncode,
                },
            )
            if result.returncode != 0:
                if drain:
                    result.check_returncode()
                self.retry_failures += 1
                self.next_background_upload = time.monotonic() + min(
                    30.0, 2.0 ** self.retry_failures
                )
                return
            self.retry_failures = 0
            self.next_background_upload = 0.0
            self.published.update(batch)
            for path in batch:
                del self.pending[path]
            atomic_json(self.state / "published-paths.json", sorted(self.published))


def enqueue(state):
    atomic_json(
        Path(state) / "cache" / "queue" / (uuid.uuid4().hex + ".json"),
        {"drv": os.environ["DRV_PATH"], "outputs": os.environ["OUT_PATHS"].split()},
    )


def publisher_running(state):
    path = Path(state) / "cache" / "worker.lock"
    if not path.exists():
        return False
    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def build_publisher_configuration(
    manifest,
    *,
    oranc="oranc",
    no_ssl=False,
):
    cache_cfg = manifest.get("cache")
    if not cache_cfg:
        raise RuntimeError("Manifest does not declare a cache configuration")
    inventory = prepare_inventory(manifest)
    return {
        "inventory": inventory,
        "public_key": cache_cfg["publicKey"],
        "registry": cache_cfg.get("registry", "ghcr.io"),
        "repository": cache_cfg["repository"],
        "trusted_public_keys": cache_cfg.get("trustedPublicKeys") or [],
        "oranc": oranc,
        "no_ssl": no_ssl,
    }


def start_publisher(
    state,
    inventory,
    *,
    public_key,
    registry,
    repository,
    trusted_public_keys,
    oranc="oranc",
    no_ssl=False,
):
    state = Path(state).resolve()
    directory = state / "cache"
    directory.mkdir(parents=True, exist_ok=True)
    for sub in ("queue", "requests", "responses"):
        (directory / sub).mkdir(exist_ok=True)
    atomic_json(
        directory / "configuration.json",
        {
            "inventory": inventory,
            "public_key": public_key,
            "registry": registry,
            "repository": repository,
            "trusted_public_keys": list(trusted_public_keys),
            "oranc": oranc,
            "no_ssl": no_ssl,
        },
    )
    hook = directory / "post-build-hook"
    hook.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})\n"
        "from cache import enqueue\n"
        f"enqueue(Path({str(state)!r}))\n"
    )
    hook.chmod(0o755)
    status_file = directory / "status.json"
    status_file.unlink(missing_ok=True)
    (directory / "stop").unlink(missing_ok=True)
    with (state / "publisher.log").open("w") as log:
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve().parent), "cache", "serve", "--state", str(state)],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    atomic_json(directory / "pid.json", process.pid)
    while not status_file.exists():
        if process.poll() is not None:
            raise RuntimeError(f"Cache publisher exited during startup; see {state / 'publisher.log'}")
        time.sleep(0.1)
    status = json.loads(status_file.read_text())
    if status["result"] != "running":
        raise RuntimeError(status.get("error", "Cache publisher did not start"))


def serve(state):
    state = Path(state).resolve()
    directory = state / "cache"
    publisher = None

    def terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    with (directory / "worker.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        active_request = None
        try:
            publisher = Publisher(state, json.loads((directory / "configuration.json").read_text()))
            atomic_json(directory / "status.json", {"result": "running"})
            publisher.reconcile()
            next_poll = 0.0
            while True:
                requests = sorted((directory / "requests").glob("*.json"))
                if requests:
                    active_request = requests[0]
                    request = json.loads(active_request.read_text())
                    publisher.phase = request["phase"]
                    publisher.retry_failures = 0
                    publisher.next_background_upload = 0.0
                    publisher.collect_queue()
                    publisher.reconcile()
                    publisher.upload(drain=True)
                    atomic_json(directory / "responses" / active_request.name, {"result": "success"})
                    active_request.unlink()
                    active_request = None
                    if request["finish"]:
                        atomic_json(directory / "status.json", {"result": "success"})
                        return
                    publisher.phase = "background"
                    next_poll = time.monotonic() + 1.0
                else:
                    now = time.monotonic()
                    if now >= next_poll:
                        publisher.collect_queue()
                        if publisher.pending and now >= publisher.next_background_upload:
                            publisher.upload(drain=False)
                        next_poll = time.monotonic() + 1.0
                    time.sleep(0.1)
        except BaseException as error:
            if isinstance(error, SystemExit) and (directory / "stop").exists():
                atomic_json(directory / "status.json", {"result": "stopped"})
                return
            phase = publisher.phase if publisher else "publisher-start"
            message = f"{type(error).__name__}: {error}"
            record(state, {"kind": "cache-error", "phase": phase, "error": message})
            if active_request is not None:
                atomic_json(
                    directory / "responses" / active_request.name,
                    {"result": "failure", "error": message},
                )
                active_request.unlink(missing_ok=True)
            atomic_json(directory / "status.json", {"result": "failure", "error": message})
            traceback.print_exc()
            raise


def checkpoint(state, phase, *, finish=False):
    state = Path(state).resolve()
    directory = state / "cache"
    request_id = uuid.uuid4().hex + ".json"
    started = time.monotonic()
    returncode = 1
    try:
        atomic_json(directory / "requests" / request_id, {"phase": phase, "finish": finish})
        response = directory / "responses" / request_id
        while not response.exists():
            status = json.loads((directory / "status.json").read_text())
            if status["result"] == "failure":
                raise RuntimeError(f"Cache publisher failed: {status['error']}; see publisher.log")
            if not publisher_running(state) and not response.exists():
                status = json.loads((directory / "status.json").read_text())
                if status["result"] == "failure":
                    raise RuntimeError(f"Cache publisher failed: {status['error']}; see publisher.log")
                raise RuntimeError("Cache publisher exited before completing publication; see publisher.log")
            time.sleep(0.1)
        reply = json.loads(response.read_text())
        if reply["result"] == "failure":
            raise RuntimeError(f"Cache publisher failed: {reply['error']}; see publisher.log")
        returncode = 0
        if finish:
            (directory / "post-build-hook").unlink(missing_ok=True)
    finally:
        record(
            state,
            {
                "kind": "cache-checkpoint",
                "phase": phase,
                "seconds": time.monotonic() - started,
                "returncode": returncode,
            },
        )


def stop_publisher(state):
    state = Path(state).resolve()
    directory = state / "cache"
    if (directory / "pid.json").exists() and publisher_running(state):
        (directory / "stop").touch()
        pid = json.loads((directory / "pid.json").read_text())
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(pid, sig)
            except ProcessLookupError:
                break
            deadline = time.monotonic() + 5
            while publisher_running(state) and time.monotonic() < deadline:
                time.sleep(0.1)
            if not publisher_running(state):
                break
    (directory / "post-build-hook").unlink(missing_ok=True)


def resolve_oranc_executable(state):
    oranc_file = Path(state) / "oranc"
    if oranc_file.exists():
        return oranc_file.read_text().strip()
    return "oranc"


def _ghcr_package_missing(proxy_uri, auth_header):
    path = urllib.parse.urlsplit(proxy_uri).path.lstrip("/")
    if not path.startswith("ghcr.io/"):
        return False
    repo = path.removeprefix("ghcr.io/")
    token_req = urllib.request.Request(
        f"https://ghcr.io/token?service=ghcr.io&scope=repository:{repo}:pull",
        headers=auth_header,
    )
    try:
        with urllib.request.urlopen(token_req, timeout=30):
            return False
    except HTTPError as token_error:
        return token_error.code in (401, 403)


def configure_client(state, *, publish=False):
    """Probe configured read substituters through the local proxy and write <state>/nix.conf."""
    state = Path(state).resolve()
    base_conf = state / "nix-base.conf"
    out_conf = state / "nix.conf"
    netrc_path = state / "oranc.netrc"
    manifest = load_manifest(state)
    cache_cfg = manifest.get("cache")
    if not cache_cfg:
        if base_conf.exists() and base_conf != out_conf:
            out_conf.write_text(base_conf.read_text())
        return []

    subs = list(cache_cfg.get("readSubstituters") or [])
    keys = list(cache_cfg.get("trustedPublicKeys") or [])
    target_uri = (cache_cfg.get("targetUri") or "").rstrip("/")
    parsed_netrc = netrc.netrc(str(netrc_path)) if netrc_path.exists() else None

    active_subs = []
    for uri in subs:
        cleaned = uri.rstrip("/")
        parsed = urllib.parse.urlsplit(cleaned)
        is_local_proxy = parsed.scheme == "http" and parsed.hostname in (
            "127.0.0.1",
            "127.0.0.2",
            "::1",
            "localhost",
        )
        if not is_local_proxy:
            active_subs.append(uri)
            continue

        auth_header = {}
        if parsed_netrc is not None and parsed.hostname:
            auth_entry = parsed_netrc.authenticators(parsed.hostname)
            if auth_entry:
                login, _, password = auth_entry
                if login and password:
                    encoded = base64.b64encode(f"{login}:{password}".encode()).decode("ascii")
                    auth_header = {"Authorization": f"Basic {encoded}"}

        req = urllib.request.Request(cleaned + "/nix-cache-info", headers=auth_header)
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                body = response.read().decode()
            if "StoreDir: /nix/store" not in body:
                raise RuntimeError(f"Unexpected nix-cache-info from {uri}")
            active_subs.append(uri)
        except HTTPError as error:
            if (
                not publish
                and cleaned == target_uri
                and (
                    error.code in (401, 403, 404)
                    or (error.code == 500 and _ghcr_package_missing(cleaned, auth_header))
                )
            ):
                continue
            raise

    source_conf = base_conf if base_conf.exists() else out_conf
    existing_lines = source_conf.read_text().splitlines() if source_conf.exists() else []
    base_lines = [
        line
        for line in existing_lines
        if not line.startswith((
            "substituters =",
            "trusted-public-keys =",
            "extra-substituters =",
            "extra-trusted-public-keys =",
            "netrc-file =",
        ))
    ]
    base_lines.append("substituters = " + " ".join(active_subs))
    base_lines.append("trusted-public-keys = " + " ".join(keys))
    if netrc_path.exists():
        base_lines.append(f"netrc-file = {netrc_path}")
    out_conf.write_text("\n".join(base_lines) + "\n")
    return active_subs


def _collect_uncovered_vm_input_paths(uncovered_vm_drvs):
    if not uncovered_vm_drvs:
        return []
    vm_nodes = json.loads(output(["nix", "derivation", "show", *uncovered_vm_drvs]))["derivations"]
    candidates = set()
    parent_drv_paths = set()
    for node in vm_nodes.values():
        inputs_obj = node.get("inputs") or {}
        for src_name in inputs_obj.get("srcs") or []:
            candidates.add(src_name if src_name.startswith("/") else f"/nix/store/{src_name}")
        for parent_drv in (inputs_obj.get("drvs") or {}).keys():
            parent_drv_paths.add(
                parent_drv if parent_drv.startswith("/") else f"/nix/store/{parent_drv}"
            )
    if parent_drv_paths:
        parent_nodes = json.loads(
            output(["nix", "derivation", "show", *sorted(parent_drv_paths)])
        )["derivations"]
        for node in parent_nodes.values():
            for out_val in (node.get("outputs") or {}).values():
                if path_suffix := out_val.get("path"):
                    candidates.add(
                        path_suffix if path_suffix.startswith("/") else f"/nix/store/{path_suffix}"
                    )
    return sorted(candidates)


def _manifest_export_outputs(manifest):
    export_targets = manifest.get("exportTargets")
    if export_targets is not None:
        raw = [
            out
            for item in export_targets
            for out in (item.get("outputs") or [])
        ]
    else:
        export_names = set(manifest.get("exportJobs") or [])
        raw = [
            out
            for group in manifest.get("groups", [])
            for entry in group.get("entries", [])
            if entry.get("name") in export_names
            for out in (entry.get("outputs") or [])
        ]
    return sorted(set(raw))


def _topological_sort_delta_paths(delta_set, infos):
    dependents = {path: [] for path in delta_set}
    in_degree = {}
    for path in sorted(delta_set):
        deps = sorted((set(infos[path].get("references") or ()) & delta_set) - {path})
        in_degree[path] = len(deps)
        for dep in deps:
            dependents[dep].append(path)

    ready = [path for path, deg in sorted(in_degree.items()) if deg == 0]
    heapq.heapify(ready)
    ordered = []
    while ready:
        current = heapq.heappop(ready)
        ordered.append(current)
        for child in sorted(dependents[current]):
            in_degree[child] -= 1
            if in_degree[child] == 0:
                heapq.heappush(ready, child)

    if len(ordered) < len(delta_set):
        ordered.extend(sorted(delta_set - set(ordered)))
    return ordered


def export_delta(state, dest, *, include_groups=None, include_exports=False):
    """Export only excluded, unsigned, or unpublished runtime closure paths via nix-store --export | zstd."""
    state = Path(state).resolve()
    dest = Path(dest).resolve()
    manifest = load_manifest(state)
    groups = manifest.get("groups", [])
    vm_groups_by_name = {group["name"]: group for group in groups if group.get("vm") is not None}

    if include_groups is None and not include_exports:
        selected_vm_names = list(vm_groups_by_name.keys())
        want_exports = True
    else:
        selected_vm_names = list(dict.fromkeys(include_groups or []))
        want_exports = bool(include_exports)

    unknown_groups = [name for name in selected_vm_names if name not in vm_groups_by_name]
    if unknown_groups:
        available = ", ".join(sorted(vm_groups_by_name)) or "(none)"
        raise RuntimeError(
            f"Unknown VM group(s) in export-delta: {', '.join(unknown_groups)}; "
            f"available VM groups: {available}"
        )

    vm_seed_candidates = []
    if selected_vm_names:
        target_vm_drvs = {
            entry["drv"]
            for name in selected_vm_names
            for entry in vm_groups_by_name[name].get("entries", [])
        }
        target_vm_names = {
            entry["name"]
            for name in selected_vm_names
            for entry in vm_groups_by_name[name].get("entries", [])
        }
        covered_vm_drvs = set()
        for group in groups:
            if group.get("vm") is not None:
                continue
            for entry in group.get("entries", []):
                prep = entry.get("prepares")
                if not prep:
                    continue
                if prep.get("drv") in target_vm_drvs or prep.get("name") in target_vm_names:
                    vm_seed_candidates.extend(entry.get("outputs") or [])
                    if prep.get("drv"):
                        covered_vm_drvs.add(prep["drv"])
        uncovered = sorted(target_vm_drvs - covered_vm_drvs)
        if uncovered:
            vm_seed_candidates.extend(_collect_uncovered_vm_input_paths(uncovered))

    seed_paths = set(valid_paths(sorted(set(vm_seed_candidates))))

    if want_exports:
        unique_exports = _manifest_export_outputs(manifest)
        missing_exports = sorted(set(unique_exports) - valid_paths(unique_exports))
        if missing_exports:
            raise RuntimeError(
                f"Declared exportJobs outputs are not realized in /nix/store: {missing_exports}"
            )
        seed_paths.update(unique_exports)

    if seed_paths:
        closure_paths = sorted(
            set(output(["nix", "path-info", "--recursive", *sorted(seed_paths)]).splitlines())
        )
        infos = path_info(closure_paths)
    else:
        infos = {}

    cache_cfg = manifest.get("cache") or {}
    trusted_keys = parse_trusted_public_keys(cache_cfg.get("trustedPublicKeys") or [])
    published_file = state / "published-paths.json"
    published = (
        set(json.loads(published_file.read_text(encoding="utf-8")))
        if published_file.exists()
        else set()
    )

    delta_set = set()
    for store_path in sorted(infos):
        if store_path in published:
            continue
        sig_state, _signer = classify_path_info_signature(store_path, infos[store_path], trusted_keys)
        if sig_state == "VALID":
            continue
        delta_set.add(store_path)

    topo_delta_paths = _topological_sort_delta_paths(delta_set, infos)
    prerequisite_paths = sorted({
        ref
        for path in topo_delta_paths
        for ref in (infos[path].get("references") or ())
        if ref not in delta_set
    })

    store_dir = dest / "store"
    if store_dir.exists():
        shutil.rmtree(store_dir)
    manifest_file = dest / "delta-manifest.json"
    manifest_file.unlink(missing_ok=True)
    dest.mkdir(parents=True, exist_ok=True)

    files = {}
    if topo_delta_paths:
        store_dir.mkdir(parents=True, exist_ok=True)
        archive_path = store_dir / "delta.nar.zst"
        exporter = subprocess.Popen(
            ["nix-store", "--export", *topo_delta_paths],
            stdout=subprocess.PIPE,
        )
        try:
            compressor = subprocess.Popen(
                ["zstd", "-q", "-3", "-o", str(archive_path)],
                stdin=exporter.stdout,
            )
        except BaseException:
            if exporter.stdout is not None:
                exporter.stdout.close()
            exporter.kill()
            exporter.wait()
            raise
        if exporter.stdout is not None:
            exporter.stdout.close()
        comp_rc = compressor.wait()
        exp_rc = exporter.wait()
        if exp_rc != 0:
            raise RuntimeError(f"nix-store --export failed with exit status {exp_rc}")
        if comp_rc != 0:
            raise RuntimeError(f"zstd compression failed with exit status {comp_rc}")

        for item in sorted(store_dir.rglob("*")):
            if item.is_symlink():
                raise RuntimeError(f"Unexpected symlink in exported delta store: {item}")
            if item.is_file():
                rel = item.relative_to(store_dir).as_posix()
                files[rel] = hashlib.sha256(item.read_bytes()).hexdigest()

    payload = {
        "paths": topo_delta_paths,
        "prerequisitePaths": prerequisite_paths,
        "files": files,
    }
    atomic_json(manifest_file, payload)
    print(
        f"Exported delta manifest to {manifest_file} "
        f"({len(topo_delta_paths)} store paths, {len(prerequisite_paths)} prerequisites, {len(files)} files)",
        flush=True,
    )
    return payload


def import_delta(src, *, state=None):
    """Verify SHA-256 integrity, substitute prerequisites, stream-import delta NARs, and link exportJobs."""
    src = Path(src).resolve()
    manifest_file = src / "delta-manifest.json"
    if not manifest_file.exists():
        raise RuntimeError(f"Delta manifest not found: {manifest_file}")
    payload = json.loads(manifest_file.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError("Delta manifest must decode to a JSON object")

    paths = payload.get("paths")
    prerequisite_paths = payload.get("prerequisitePaths", [])
    expected_files = payload.get("files")
    if not isinstance(paths, list) or not all(
        isinstance(p, str) and p.startswith("/nix/store/") for p in paths
    ):
        raise RuntimeError("Delta manifest 'paths' must be a list of /nix/store/... strings")
    if not isinstance(prerequisite_paths, list) or not all(
        isinstance(p, str) and p.startswith("/nix/store/") for p in prerequisite_paths
    ):
        raise RuntimeError("Delta manifest 'prerequisitePaths' must be a list of /nix/store/... strings")
    if not isinstance(expected_files, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and len(v) == 64
        for k, v in expected_files.items()
    ):
        raise RuntimeError("Delta manifest 'files' must map relative paths to 64-hex SHA-256 digests")
    for rel_key in expected_files:
        rel_parts = Path(rel_key).parts
        if not rel_parts or Path(rel_key).is_absolute() or ".." in rel_parts:
            raise RuntimeError(f"Invalid relative file path in delta manifest: {rel_key!r}")

    store_dir = src / "store"
    actual_files = {}
    if store_dir.is_symlink():
        raise RuntimeError(f"Unexpected symlink for delta store directory: {store_dir}")
    if store_dir.exists():
        for entry in sorted(store_dir.rglob("*")):
            if entry.is_symlink():
                raise RuntimeError(f"Unexpected symlink in delta store: {entry}")
            if entry.is_file():
                actual_files[entry.relative_to(store_dir).as_posix()] = entry

    missing = sorted(set(expected_files) - set(actual_files))
    if missing:
        raise RuntimeError(f"Missing files in delta store {store_dir}: {missing}")
    unexpected = sorted(set(actual_files) - set(expected_files))
    if unexpected:
        raise RuntimeError(f"Unexpected files in delta store {store_dir}: {unexpected}")

    for rel, expected_sha in sorted(expected_files.items()):
        actual_sha = hashlib.sha256(actual_files[rel].read_bytes()).hexdigest()
        if actual_sha != expected_sha.lower():
            raise RuntimeError(
                f"SHA-256 checksum mismatch for delta file '{rel}': "
                f"expected {expected_sha}, got {actual_sha}"
            )

    if paths:
        if "delta.nar.zst" not in actual_files:
            raise RuntimeError("Delta manifest lists paths to import, but delta.nar.zst is missing")
        missing_prereqs = sorted(set(prerequisite_paths) - valid_paths(prerequisite_paths))
        if missing_prereqs:
            subprocess.run(
                ["nix", "build", "--no-link", "--max-jobs", "0", *missing_prereqs],
                check=True,
            )
        archive_path = actual_files["delta.nar.zst"]
        decomp = subprocess.Popen(
            ["zstd", "-d", "-c", str(archive_path)],
            stdout=subprocess.PIPE,
        )
        try:
            importer = subprocess.Popen(
                ["nix-store", "--import"],
                stdin=decomp.stdout,
                stdout=subprocess.DEVNULL,
            )
        except BaseException:
            if decomp.stdout is not None:
                decomp.stdout.close()
            decomp.kill()
            decomp.wait()
            raise
        if decomp.stdout is not None:
            decomp.stdout.close()
        import_rc = importer.wait()
        decomp_rc = decomp.wait()
        if decomp_rc != 0:
            raise RuntimeError(f"zstd decompression failed with exit status {decomp_rc}")
        if import_rc != 0:
            raise RuntimeError(f"nix-store --import failed with exit status {import_rc}")
        missing_imported = sorted(set(paths) - valid_paths(paths))
        if missing_imported:
            raise RuntimeError(f"Delta archive failed to realize declared paths: {missing_imported}")

    if state is not None:
        state_path = Path(state).resolve()
        if has_manifest(state_path):
            manifest = load_manifest(state_path)
            export_outputs = _manifest_export_outputs(manifest)
            missing_exports = sorted(set(export_outputs) - valid_paths(export_outputs))
            if missing_exports:
                subprocess.run(
                    ["nix", "build", "--no-link", "--max-jobs", "0", *missing_exports],
                    check=True,
                )
            link_job_outputs(state_path, manifest)

    print(f"Imported {len(paths)} verified delta store paths from {src}", flush=True)
    return payload


def run_cache_command(
    *,
    operation,
    state=None,
    phase="publication",
    finish=False,
    no_ssl=False,
    publish=False,
    dest=None,
    src=None,
    include_groups=None,
    include_exports=False,
):
    if operation == "import-delta":
        if src is None:
            raise ValueError("cache import-delta requires src")
        return import_delta(src, state=state)

    if state is None:
        raise ValueError(f"cache {operation} requires state")
    state = Path(state).resolve()
    if operation == "configure-client":
        configure_client(state, publish=publish)
    elif operation == "start":
        manifest = load_manifest(state)
        cfg = build_publisher_configuration(
            manifest,
            oranc=resolve_oranc_executable(state),
            no_ssl=no_ssl,
        )
        start_publisher(
            state,
            cfg["inventory"],
            public_key=cfg["public_key"],
            registry=cfg["registry"],
            repository=cfg["repository"],
            trusted_public_keys=cfg["trusted_public_keys"],
            oranc=cfg["oranc"],
            no_ssl=cfg["no_ssl"],
        )
    elif operation == "serve":
        serve(state)
    elif operation == "checkpoint":
        checkpoint(state, phase, finish=finish)
    elif operation == "stop":
        stop_publisher(state)
    elif operation == "export-delta":
        if dest is None:
            raise ValueError("cache export-delta requires dest")
        return export_delta(
            state,
            dest,
            include_groups=include_groups,
            include_exports=include_exports,
        )
    else:
        raise ValueError(f"Unsupported cache operation: {operation}")
