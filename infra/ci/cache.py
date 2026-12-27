#!/usr/bin/env python3
"""Classify store paths via local Ed25519 signature provenance and publish signed OCI caches."""

import base64
from contextlib import contextmanager
import errno
from functools import cache
import json
import netrc
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from urllib.error import HTTPError
import urllib.parse
import urllib.request
import uuid

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

try:
    from .build import valid_paths
    from .report import load_manifest, record
except ImportError:
    from build import valid_paths
    from report import load_manifest, record


UPLOAD_PARALLEL = 4
BACKGROUND_BATCH = 16
DRAIN_BATCH = 64
PUSH_TIMEOUT_SECONDS = 1800
FINALIZE_DRAIN_SECONDS = 720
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
            key = Ed25519PublicKey.from_public_bytes(base64.b64decode(raw_b64, validate=True))
        except ValueError as error:
            raise ValueError(f"Invalid Ed25519 trusted-public-key '{entry}': {error}") from error
        candidates = parsed.setdefault(name, [])
        if key not in candidates:
            candidates.append(key)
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
        try:
            signature = base64.b64decode(sig_b64, validate=True)
        except ValueError:
            continue
        for public_key in trusted_keys.get(signer_name, ()):
            try:
                public_key.verify(signature, fingerprint)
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


def derivation_outputs(node):
    return {
        "/nix/store/" + value["path"]
        for value in node["outputs"].values()
        if value.get("path")
    }


def prepare_inventory(manifest, *, group_name=None):
    if group_name is None:
        roots = list(manifest.get("roots") or [])
    else:
        group = next((g for g in manifest.get("groups", []) if g["name"] == group_name), None)
        if group is None:
            available = ", ".join(g["name"] for g in manifest.get("groups", [])) or "(none)"
            raise RuntimeError(f"Unknown build group '{group_name}'; available groups: {available}")
        entry_drvs = {
            entry["drv"]
            for entry in group.get("entries", [])
            if entry.get("drv")
        }
        prepared_candidates = [
            entry["prepares"]["drv"]
            for entry in group.get("entries", [])
            if entry.get("prepares") and entry["prepares"].get("drv")
        ]
        valid_prepared = valid_paths(prepared_candidates) if prepared_candidates else set()
        roots = sorted(entry_drvs | valid_prepared)

    cache_cfg = manifest.get("cache") or {}
    excluded_paths = cache_cfg.get("excludedPaths") or []
    excluded_drvs = cache_cfg.get("excludedDerivations") or []
    bundles_list = cache_cfg.get("bundles") or []

    graph = (
        json.loads(output(["nix", "derivation", "show", "--recursive", *roots]))["derivations"]
        if roots
        else {}
    )
    excluded = {store_root(path) for path in excluded_paths}
    restricted = {Path(drv).name for drv in excluded_drvs}
    private_drvs = set()
    private_outputs = set()
    for item in cache_cfg.get("privateBuilds") or []:
        drv = Path(item["drv"]).name
        restricted.add(drv)
        excluded.update(item["outputs"])
        if group_name is None or drv in graph:
            private_drvs.add(drv)
            private_outputs.update(item["outputs"])
    for drv in restricted & graph.keys():
        excluded.update(derivation_outputs(graph[drv]))
    if bundles_list:
        if group_name is None:
            active_bundles = list(bundles_list)
        else:
            valid_bundle_set = valid_paths(bundles_list)
            active_bundles = [
                b for b in bundles_list if Path(b).name in graph or b in valid_bundle_set
            ]
        if active_bundles:
            bundles = json.loads(
                output(["nix", "derivation", "show", "--recursive", *active_bundles])
            )["derivations"]

            @cache
            def embeds_restricted(drv):
                node = bundles[drv]
                return (
                    drv in restricted
                    or not derivation_outputs(node).isdisjoint(excluded)
                    or any("/nix/store/" + path in excluded for path in node["inputs"]["srcs"])
                    or any(embeds_restricted(parent) for parent in node["inputs"]["drvs"])
                )

            embedded = {drv for drv in bundles if embeds_restricted(drv)}
            for drv in embedded:
                excluded.update(derivation_outputs(bundles[drv]))
            for bundle in active_bundles:
                drv = Path(bundle).name
                if drv in embedded and (group_name is None or drv in graph):
                    private_drvs.add(drv)
                    private_outputs.update(derivation_outputs(bundles[drv]))
    root_drvs = {Path(drv).name for drv in roots}
    root_drvs.update(
        Path(entry["rawCheck"]["drv"]).name
        for group in manifest.get("groups", [])
        for entry in group.get("entries", [])
        if entry.get("rawCheck") and entry["drv"] in roots
    )
    substitutable_drvs = []
    outputs = set()
    for drv, node in graph.items():
        if not derivation_allows_substitutes(node) or derivation_prefers_local_build(node):
            continue
        if drv not in root_drvs and "kvm" in derivation_system_features(node):
            continue
        drv_outputs = derivation_outputs(node)
        if drv_outputs:
            substitutable_drvs.append(drv)
            outputs.update(drv_outputs)
    inventory = {
        "derivations": sorted(substitutable_drvs),
        "outputs": sorted(outputs),
        "excluded": sorted(excluded),
    }
    if cache_cfg.get("private"):
        inventory["private"] = {
            "derivations": sorted(private_drvs),
            "outputs": sorted(private_outputs),
            "excluded": [],
        }
    return inventory


def remaining_timeout(deadline, timeout=None):
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Cache publication deadline exceeded")
    return remaining if timeout is None else min(timeout, remaining)


def path_info(paths, *, deadline=None):
    if not paths:
        return {}
    return json.loads(
        output(
            ["nix", "path-info", "--json", "--json-format", "1", "--stdin"],
            input="".join(path + "\n" for path in sorted(paths)),
            timeout=remaining_timeout(deadline),
        )
    )


def closure_signed(root):
    """Require a trusted signature even on locally built and content-addressed paths."""
    keys = parse_trusted_public_keys(output(["nix", "config", "show", "trusted-public-keys"]).split())
    closure = json.loads(output(["nix", "path-info", "--recursive", "--json", "--json-format", "1", root]))
    return root in closure and all(
        classify_path_info_signature(path, info, keys)[0] == "VALID" for path, info in closure.items()
    )


def cache_targets(cfg):
    targets = {"public": cfg}
    if cfg.get("private") is not None:
        private = cfg["private"]

        def destination(target):
            registry = target.get("registry", "ghcr.io").lower().removesuffix(":443")
            return registry, target["repository"].lower()

        if destination(private) == destination(cfg):
            raise RuntimeError("Public and private caches must use distinct repositories")
        targets["private"] = private
    return targets


def probe_identity(manifest, cfg):
    return [manifest["upgrade"]["head"], cfg["registry"], cfg["repository"], cfg["targetUri"], cfg["publicKey"]]


def probe_marker(state, tier):
    return state / "cache" / ("unreachable.json" if tier == "public" else "private-unreachable.json")


def probe_target(state):
    """Probe each direct upload endpoint before initializing an upgrade runner."""
    manifest = load_manifest(state)
    cfg = manifest["cache"]
    targets = cache_targets(cfg)
    for tier in targets:
        probe_marker(state, tier).unlink(missing_ok=True)
    if (
        "upgrade" not in manifest or cfg["mode"] != "incremental"
        or urllib.request.getproxies().keys() & {"http", "https", "all"}
    ):
        return
    for tier, target in targets.items():
        if target["targetUri"] in cfg["readSubstituters"] and registry_unreachable(target):
            atomic_json(probe_marker(state, tier), probe_identity(manifest, target))


def registry_unreachable(cfg):
    registry = cfg["registry"]
    endpoint = urllib.parse.urlsplit("//" + registry)
    target = cfg["targetUri"]
    if (
        target != f"http://127.0.0.2:37515/{registry}/{cfg['repository']}"
        or not endpoint.hostname or endpoint.port == 0 or endpoint.username is not None
        or endpoint.path or endpoint.query or endpoint.fragment
    ):
        return False
    try:
        with socket.create_connection((endpoint.hostname, endpoint.port or 443), timeout=5, all_errors=True):
            return False
    except ExceptionGroup as failures:
        if not all(
            isinstance(e, OSError) and e.errno in {errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH}
            for e in failures.exceptions
        ):
            raise
    return True


def target_unreachable(state, manifest, tier="public"):
    marker = probe_marker(state, tier)
    if "upgrade" not in manifest or not marker.exists():
        return False
    target = cache_targets(manifest["cache"])[tier]
    if json.loads(marker.read_text()) != probe_identity(manifest, target):
        raise RuntimeError("Registry probe does not match the upgrade candidate")
    return True


def verify_build_isolation(*, euid=None):
    if (os.geteuid() if euid is None else euid) != 0:
        return
    try:
        group = output(["nix", "config", "show", "build-users-group"])
    except (OSError, subprocess.CalledProcessError) as error:
        raise RuntimeError("Cannot verify Nix build-users-group") from error
    if group != "nixbld":
        raise RuntimeError("Cache signing as root requires build-users-group = nixbld")


def consume_signing_key_file(key_path, *, require_root_owner=None):
    if "ORANC_SIGNING_KEY" in os.environ:
        raise RuntimeError("ORANC_SIGNING_KEY must not be passed in os.environ")
    if key_path is None:
        raise RuntimeError("Cache signing requires --signing-key-file")
    verify_build_isolation()
    if require_root_owner is None:
        require_root_owner = os.geteuid() == 0
    try:
        # Avoid blocking on a FIFO. Recheck the actual descriptor before reading.
        if not stat.S_ISREG(os.lstat(key_path).st_mode):
            raise RuntimeError("Cannot open signing key: expected a regular file")
        fd = os.open(key_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as error:
        raise RuntimeError("Cannot open one-time signing key file") from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (info.st_mode & 0o777) != 0o600:
            raise RuntimeError("Signing key must be a regular file with mode 0600")
        if require_root_owner and (info.st_uid != 0 or info.st_gid != 0):
            raise RuntimeError("Signing key file must be owned by root:root")
        with os.fdopen(fd, closefd=False) as stream:
            key = stream.read().strip()
        if not key:
            raise RuntimeError("Empty signing key file")
        return key
    finally:
        os.close(fd)
        os.unlink(key_path)


def initialize_targets(state, *, signing_key_file, skip_initialize=False):
    signing_key = consume_signing_key_file(signing_key_file)
    manifest = load_manifest(state)
    targets = cache_targets(manifest["cache"])
    actual = output(["nix", "key", "convert-secret-to-public"], input=signing_key)
    for tier, target in targets.items():
        if actual != target["publicKey"]:
            raise RuntimeError(f"ORANC_SIGNING_KEY does not match the {tier} cache public key")
    if skip_initialize:
        return
    for tier, target in targets.items():
        subprocess.run(
            [
                resolve_oranc_executable(state), "push",
                "--registry", target.get("registry", "ghcr.io"),
                "--repository", target["repository"], "--parallel", "1",
                *(["--dry-run"] if target_unreachable(state, manifest, tier) else []),
                "initialize", "--priority", "41",
            ],
            env=os.environ | {"ORANC_SIGNING_KEY": signing_key},
            check=True,
            timeout=60,
        )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def assert_ghcr_repository_private(repository, *, token=None, api_url=None, deadline=None):
    if not isinstance(repository, str) or "/" not in repository:
        raise RuntimeError("Expected a GHCR repository of the form owner/package")
    owner, package_name = repository.split("/", 1)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", owner) or not all(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", part) for part in package_name.split("/")
    ):
        raise RuntimeError("Invalid GHCR repository")
    token = (token or os.environ.get("ORANC_PASSWORD") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("GitHub Packages visibility check requires a bearer token")
    api = (api_url or os.environ.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
    package = urllib.parse.quote(package_name, safe="")
    opener = urllib.request.build_opener(_NoRedirect())
    for endpoint in ("users", "orgs"):
        request = urllib.request.Request(
            f"{api}/{endpoint}/{owner}/packages/container/{package}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "nix-ci",
            },
        )
        timeout = remaining_timeout(deadline, 30)
        try:
            with opener.open(request, timeout=timeout) as response:
                if response.status != 200:
                    raise RuntimeError(f"GitHub Packages returned HTTP {response.status}")
                payload = json.load(response)
        except HTTPError as error:
            error.close()
            if endpoint == "users" and error.code == 404:
                continue
            raise RuntimeError(f"GitHub Packages returned HTTP {error.code} for {repository}") from error
        except (OSError, ValueError) as error:
            raise RuntimeError(f"Cannot verify GitHub Packages visibility for {repository}") from error
        if not isinstance(payload, dict) or payload.get("visibility") != "private":
            raise RuntimeError(f"GitHub Packages did not confirm private visibility for {repository}")
        return


class Publisher:
    def __init__(self, state, configuration, *, signing_key, tier="public"):
        self.state = Path(state)
        self.tier = tier
        manifest = load_manifest(self.state)
        targets = cache_targets(manifest.get("cache") or {})
        cfg = targets[tier]
        self.target_uri = cfg.get("targetUri")
        self.shared_key = len(targets) > 1
        bootstrap = self.state / "oranc-root"
        self.bootstrap = set()
        if bootstrap.exists() and not self.shared_key:
            self.bootstrap.update(output(["nix-store", "-qR", bootstrap.read_text().strip()]).splitlines())
        if tier == "private":
            configuration = {
                **configuration,
                "inventory": configuration["inventory"]["private"],
                "registry": cfg["registry"],
                "repository": cfg["repository"],
                "public_key": cfg["publicKey"],
            }
        self.configuration = configuration
        self.upgrade = manifest.get("upgrade")
        self.dry_run = target_unreachable(self.state, manifest, tier)
        if self.dry_run:
            if (
                configuration["registry"] != cfg["registry"] or configuration["repository"] != cfg["repository"]
                or configuration["public_key"] != cfg["publicKey"] or configuration.get("no_ssl")
                or not os.environ.get("ORANC_USERNAME") or not os.environ.get("ORANC_PASSWORD")
            ):
                raise RuntimeError("Missing or inconsistent registry publication settings")
        self.inventory = configuration["inventory"]
        self.outputs = set(self.inventory["outputs"])
        self.derivations = set(self.inventory["derivations"])
        self.excluded = set(self.inventory["excluded"])

        self.signing_key = signing_key
        actual = output(
            ["nix", "key", "convert-secret-to-public"],
            input=self.signing_key,
        )
        if actual != configuration["public_key"]:
            raise RuntimeError("ORANC_SIGNING_KEY does not match the declared cache public key")
        self.public_key = actual
        if self.dry_run:
            key = base64.b64decode(self.signing_key.split(":", 1)[1], validate=True)
            if Ed25519PrivateKey.from_private_bytes(key[:32]).public_key().public_bytes_raw() != key[32:]:
                raise RuntimeError("Invalid cache signing key")

        self.target_keys = parse_trusted_public_keys([self.public_key])
        self.upstream_keys = parse_trusted_public_keys(
            key for key in configuration.get("trusted_public_keys") or [] if key.strip() != self.public_key
        )

        self.seen = set()
        self.pending = {}
        self.published = set()
        self.visibility_verified = False
        self.background_phase = f"publish-{configuration.get('group') or 'dependencies'}" if self.dry_run else "background"
        self.phase = self.background_phase
        self.retry_failures = 0
        self.next_background_upload = 0.0

    def record(self, event, filename="timings.jsonl"):
        record(self.state, {"tier": self.tier, "phase": self.phase, **event}, filename)

    def discover(self, paths, *, deadline=None):
        """Traverse runtime references up to excluded boundaries and classify local Ed25519 signatures."""
        frontier = set(paths) - self.seen
        infos = {}
        while frontier:
            batch = path_info(frontier, deadline=deadline)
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
        self.record(
            {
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
            sig_state, _ = classify_path_info_signature(store_path, info, self.upstream_keys)
            if self.dry_run and sig_state == "MALFORMED":
                raise RuntimeError(f"Invalid store path metadata: {store_path}")
            if sig_state == "VALID":
                upstream_hits.add(store_path)
            elif classify_path_info_signature(store_path, info, self.target_keys)[0] == "VALID":
                target_hits.add(store_path)
            else:
                newly_pending[store_path] = info

        # Both repositories and the bootstrap archive can carry the same signature.
        ambiguous = target_hits if self.shared_key else target_hits & self.bootstrap
        if ambiguous and self.target_uri:
            missing = ambiguous if self.dry_run else set(output([
                "nix-store", "--store", self.target_uri, "--check-validity", "--print-invalid", *sorted(ambiguous),
            ], timeout=remaining_timeout(deadline)).splitlines())
            for path in missing:
                target_hits.remove(path)
                newly_pending[path] = candidates[path]

        self.pending.update(newly_pending)
        self.record(
            {
                "kind": "publication",
                "candidates": len(infos),
                "excluded": len(excluded),
                "upstreamHits": len(upstream_hits),
                "targetHits": len(target_hits),
                "pending": len(newly_pending),
                "narBytes": sum(info["narSize"] for info in newly_pending.values()),
            },
        )
        self.record(
            {
                "stage": "upload",
                "upstreamHits": sorted(upstream_hits),
                "targetHits": sorted(target_hits),
                "pending": {path: info["narSize"] for path, info in newly_pending.items()},
            },
            "publication-paths.jsonl",
        )

    def reconcile(self, *, deadline=None):
        paths = valid_paths(sorted(self.outputs - self.seen), timeout=remaining_timeout(deadline))
        self.discover(paths, deadline=deadline)

    def upload(self, *, drain, deadline=None):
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
        if self.dry_run:
            command.append("--dry-run")
        ordered = [
            path
            for path, _info in sorted(
                self.pending.items(),
                key=lambda item: (-item[1]["narSize"], item[0]),
            )
        ]
        if not ordered:
            return
        if (
            self.tier == "private"
            and not self.dry_run
            and not self.visibility_verified
            and settings.get("registry", "ghcr.io").lower().removesuffix(":443") == "ghcr.io"
        ):
            assert_ghcr_repository_private(settings["repository"], deadline=deadline)
            self.visibility_verified = True
        batch_size = DRAIN_BATCH if drain else BACKGROUND_BATCH
        batches = (
            [ordered[idx : idx + batch_size] for idx in range(0, len(ordered), batch_size)]
            if drain
            else [ordered[:batch_size]]
        )
        push_timeout = settings.get("push_timeout_seconds", PUSH_TIMEOUT_SECONDS)
        upload_env = os.environ | {"ORANC_SIGNING_KEY": self.signing_key}
        for batch in batches:
            parallel = max(1, min(UPLOAD_PARALLEL, len(batch)))
            nar_bytes = sum(self.pending[p]["narSize"] for p in batch)
            started = time.monotonic()
            if self.dry_run:
                subprocess.run(
                    ["nix-store", "--verify-path", *batch], check=True,
                    timeout=remaining_timeout(deadline, push_timeout),
                )
            timeout = remaining_timeout(deadline, push_timeout)
            try:
                result = subprocess.run(
                    [*command, "--parallel", str(parallel)],
                    input="".join(path + "\n" for path in batch),
                    text=True,
                    env=upload_env,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired as error:
                self.record(
                    {
                        "kind": "cache-upload",
                        "paths": len(batch),
                        "narBytes": nar_bytes,
                        "seconds": time.monotonic() - started,
                        "returncode": 124,
                        "timedOut": True,
                    },
                )
                if drain or self.upgrade:
                    raise TimeoutError(
                        f"oranc push timed out after {timeout}s ({len(batch)} paths)"
                    ) from error
                self.retry_failures += 1
                self.next_background_upload = time.monotonic() + min(
                    30.0, 2.0 ** self.retry_failures
                )
                return
            self.record(
                {
                    "kind": "cache-upload",
                    "paths": len(batch),
                    "narBytes": nar_bytes,
                    "seconds": time.monotonic() - started,
                    "returncode": result.returncode,
                    **({"dryRun": True, "candidate": self.upgrade["head"]} if self.dry_run else {}),
                },
            )
            if result.returncode != 0:
                if drain or self.upgrade:
                    result.check_returncode()
                self.retry_failures += 1
                self.next_background_upload = time.monotonic() + min(
                    30.0, 2.0 ** self.retry_failures
                )
                return
            self.retry_failures = 0
            self.next_background_upload = 0.0
            for path in batch:
                del self.pending[path]
            if not self.dry_run:
                self.published.update(batch)
                receipt = "private-published-paths.json" if self.tier == "private" else "published-paths.json"
                atomic_json(self.state / receipt, sorted(self.published))


def collect_queue(directory, publishers, *, deadline=None):
    paths = {tier: set() for tier in publishers}
    for event_file in sorted((directory / "queue").glob("*.json")):
        event = json.loads(event_file.read_text())
        for tier, publisher in publishers.items():
            if Path(event["drv"]).name in publisher.derivations:
                paths[tier].update(publisher.outputs.intersection(event["outputs"]))
        event_file.unlink()
    for tier, outputs in paths.items():
        if outputs:
            publishers[tier].discover(outputs, deadline=deadline)


def enqueue(state):
    atomic_json(
        Path(state) / "cache" / "queue" / (uuid.uuid4().hex + ".json"),
        {"drv": os.environ["DRV_PATH"], "outputs": os.environ["OUT_PATHS"].split()},
    )


def build_publisher_configuration(
    manifest,
    *,
    group_name=None,
    oranc="oranc",
    no_ssl=False,
):
    cache_cfg = manifest.get("cache")
    if not cache_cfg:
        raise RuntimeError("Manifest does not declare a cache configuration")
    inventory = prepare_inventory(manifest, group_name=group_name)
    return {
        "inventory": inventory,
        "public_key": cache_cfg["publicKey"],
        "registry": cache_cfg.get("registry", "ghcr.io"),
        "repository": cache_cfg["repository"],
        "trusted_public_keys": cache_cfg.get("trustedPublicKeys") or [],
        "oranc": oranc,
        "no_ssl": no_ssl,
    }


class InProcessPublisher:
    """Serialize queue consumption and checkpoints for one build invocation."""

    def __init__(self, state, *, signing_key_file, group_name=None, configuration=None):
        self.state = Path(state).resolve()
        self.directory = self.state / "cache"
        self.hook = self.directory / "post-build-hook"
        self.status = self.directory / "status.json"
        self.log = self.state / "publisher.log"
        self.publishers = {}
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._background, name="cache-publisher", daemon=True)
        self.failure = None
        self.finished = False
        self.tier = "public"

        (self.directory / "queue").mkdir(parents=True, exist_ok=True)
        self.log.touch()
        try:
            signing_key = consume_signing_key_file(signing_key_file)
            manifest = load_manifest(self.state)
            if configuration is None:
                configuration = build_publisher_configuration(
                    manifest, group_name=group_name, oranc=resolve_oranc_executable(self.state),
                )
            for tier in cache_targets(manifest.get("cache") or {}):
                self.tier = tier
                self.publishers[tier] = Publisher(
                    self.state, configuration | {"group": group_name}, tier=tier, signing_key=signing_key,
                )
            for tier, publisher in self.publishers.items():
                self.tier = tier
                publisher.reconcile()
            self.hook.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "sys.dont_write_bytecode = True\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})\n"
                "from cache import enqueue\n"
                f"enqueue(Path({str(self.state)!r}))\n"
            )
            self.hook.chmod(0o755)
            atomic_json(self.status, {"result": "running"})
            self.thread.start()
        except BaseException as error:
            self.hook.unlink(missing_ok=True)
            self._fail("publisher-start", error)
            raise

    def _fail(self, phase, error):
        self.failure = error
        self.stop_event.set()
        message = f"{type(error).__name__}: {error}"
        traceback.print_exception(error)
        with self.log.open("a") as stream:
            traceback.print_exception(error, file=stream)
        atomic_json(self.status, {"result": "failure", "error": message, "tiers": [self.tier]})
        record(self.state, {"kind": "cache-error", "phase": phase, "tier": self.tier, "error": message})

    def _background(self):
        while not self.stop_event.is_set():
            with self.lock:
                if self.stop_event.is_set():
                    return
                try:
                    # An in-flight batch must also fit within the shutdown window.
                    deadline = time.monotonic() + FINALIZE_DRAIN_SECONDS
                    collect_queue(self.directory, self.publishers, deadline=deadline)
                    for tier, publisher in self.publishers.items():
                        if self.stop_event.is_set():
                            return
                        self.tier = tier
                        if publisher.pending and time.monotonic() >= publisher.next_background_upload:
                            publisher.upload(drain=False, deadline=deadline)
                except BaseException as error:
                    self._fail(self.publishers[self.tier].phase, error)
                    return
            self.stop_event.wait(1)

    def checkpoint(self, phase, *, finish=False, deadline=None):
        if self.finished:
            raise RuntimeError("Cache publisher has already finished")
        started = time.monotonic()
        returncode = 1
        try:
            if finish:
                self.finished = True
                self.stop_event.set()
                self.hook.unlink(missing_ok=True)
                self.thread.join(timeout=remaining_timeout(deadline))
                if self.thread.is_alive():
                    raise TimeoutError("Timed out waiting for background publication")
            wait = remaining_timeout(deadline)
            if not self.lock.acquire(timeout=wait if wait is not None else -1):
                raise TimeoutError("Timed out waiting for the cache publisher lock")
            try:
                if self.failure is not None:
                    raise RuntimeError(f"Cache publisher failed: {self.failure}; see publisher.log") from self.failure
                for tier, publisher in self.publishers.items():
                    self.tier = tier
                    if publisher.dry_run and phase != publisher.background_phase:
                        raise RuntimeError("Cache checkpoint does not match the publication phase")
                    publisher.phase = phase
                    publisher.retry_failures = 0
                    publisher.next_background_upload = 0.0
                collect_queue(self.directory, self.publishers, deadline=deadline)
                for tier, publisher in self.publishers.items():
                    self.tier = tier
                    publisher.reconcile(deadline=deadline)
                    publisher.upload(drain=True, deadline=deadline)
                    publisher.phase = publisher.background_phase
                remaining_timeout(deadline)
                atomic_json(self.status, {"result": "success" if finish else "running"})
                returncode = 0
            finally:
                self.lock.release()
        except BaseException as error:
            if self.failure is None:
                self._fail(phase, error)
            raise
        finally:
            elapsed = time.monotonic() - started
            for tier in ([self.tier] if returncode else self.publishers):
                publisher = self.publishers[tier]
                event = {
                    "kind": "cache-checkpoint", "phase": phase, "tier": tier,
                    "seconds": elapsed, "returncode": returncode,
                }
                if finish and not returncode and publisher.dry_run:
                    event["dryRunCandidate"] = publisher.upgrade["head"]
                record(self.state, event)


@contextmanager
def publishing(state, *, signing_key_file, group_name=None, configuration=None):
    publisher = InProcessPublisher(
        state, signing_key_file=signing_key_file, group_name=group_name, configuration=configuration,
    )
    succeeded = False
    try:
        yield publisher
        succeeded = True
    finally:
        if not publisher.finished:
            try:
                publisher.checkpoint(
                    f"publish-{group_name or 'dependencies'}", finish=True,
                    deadline=time.monotonic() + FINALIZE_DRAIN_SECONDS,
                )
            except BaseException:
                # The checkpoint already recorded its failure. Preserve any primary build error.
                if succeeded:
                    raise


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
    targets = {
        (cfg.get("targetUri") or "").rstrip("/"): publish and target_unreachable(state, manifest, tier)
        for tier, cfg in cache_targets(cache_cfg).items()
    }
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
        if targets.get(cleaned):
            if not auth_header:
                raise RuntimeError("Missing credentials for the target cache")
            continue
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                body = response.read().decode()
            if "StoreDir: /nix/store" not in body:
                raise RuntimeError(f"Unexpected nix-cache-info from {uri}")
            active_subs.append(uri)
        except HTTPError as error:
            if (
                (not publish or cleaned not in targets)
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


def run_cache_command(*, operation, state, signing_key_file=None, skip_initialize=False, publish=False):
    state = Path(state).resolve()
    if operation == "probe-target":
        probe_target(state)
    elif operation == "initialize":
        initialize_targets(state, signing_key_file=signing_key_file, skip_initialize=skip_initialize)
    elif operation == "configure-client":
        configure_client(state, publish=publish)
    else:
        raise ValueError(f"Unsupported cache operation: {operation}")
