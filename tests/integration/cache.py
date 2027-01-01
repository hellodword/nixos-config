"""Integration tests for local Ed25519 signature provenance, multi-source deduplication, and signed OCI cache publication."""

import argparse
import base64
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stderr
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen

from tests.integration import finish_precheck, precheck
from tests.support import ROOT

sys.path.insert(0, str(ROOT / "infra/ci"))
import build
import cache
import evaluate
import report

run_build, valid_paths = build.run_build, build.valid_paths
read_records, render = report.read_records, report.render
checks = precheck("cache")


def run(args, **kwargs):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, **kwargs).stdout


def verify(uri, roots, public):
    run(["nix", "store", "verify", "--store", uri, "--sigs-needed", "1",
         "--option", "narinfo-cache-negative-ttl", "0", "--option", "trusted-public-keys", public,
         "--option", "extra-trusted-public-keys", "", *roots], stderr=subprocess.PIPE)


def assert_absent_from_cache(uri, paths, public):
    for path in paths:
        with expect_error(subprocess.CalledProcessError):
            verify(uri, [path], public)


def events_of_kind(state, kind):
    return [event for event in read_records(state / "timings.jsonl") if event["kind"] == kind]


def publication_paths(directory, stage, field):
    records = read_records(directory / "publication-paths.jsonl")
    paths = {path for row in records if row["stage"] == stage for path in row[field]}
    total = sum(event[field] for event in events_of_kind(directory, "publication"))
    checks.expect(total == len(paths), "metrics", field)
    return paths


def startup_messages(path):
    with path.open(errors="replace") as log:
        for line in log:
            message = line.strip()
            if message == "stack backtrace:":
                # Keep the oranc panic in the bounded log excerpt.
                break
            if message.startswith("{"):
                try:
                    message = json.loads(message).get("msg")
                except json.JSONDecodeError:
                    continue
            if not isinstance(message, str) or not message:
                continue
            if re.search(r"(?i)authorization|password|passwd|secret|token|signing[_ -]?key|basic |bearer |\$2[aby]\$", message):
                message = "[redacted]"
            yield message[:256]


def wait_for_service(process, log_path, *, oranc_port=None, expected_status=200):
    registry = oranc_port is None
    name, path = ("registry", "/v2/") if registry else ("oranc", "/")
    greeting = b"oranc: OCI Registry As Nix Cache"
    port = oranc_port
    last = "no listening address"
    deadline = time.monotonic() + 30
    while process.poll() is None and time.monotonic() < deadline:
        if port is None:
            for message in startup_messages(log_path):
                match = re.fullmatch(r"listening on 127\.0\.0\.1:([1-9][0-9]{0,4})", message)
                if match and int(match[1]) <= 65535:
                    port = int(match[1])
                    break
        if port is not None:
            try:
                with closing(HTTPConnection("127.0.0.1", port, timeout=1)) as connection:
                    connection.request("GET", path)
                    with connection.getresponse() as response:
                        status = response.status
                        matched = (
                            response.getheader("Docker-Distribution-API-Version") == "registry/2.0"
                            if registry else response.read(len(greeting) + 1) == greeting
                        )
                if status == expected_status and matched:
                    if process.poll() is None:
                        return port
                    break
                last = f"HTTP {status}" + ("" if matched else f" without {name} identity")
            except (OSError, HTTPException) as error:
                last = type(error).__name__
        time.sleep(0.1)
    status = process.poll()
    reason = f"exited with status {status}" if status is not None else "timed out"
    tail = list(deque(startup_messages(log_path), maxlen=6))
    raise RuntimeError(f"{name} {reason} waiting for {path} HTTP {expected_status} (last: {last}): {tail!r}")


@contextmanager
def listening(command, log_path, **probe):
    with log_path.open("wb") as log:
        process = subprocess.Popen(command, stdout=log, stderr=log)
    try:
        yield process, wait_for_service(process, log_path, **probe)
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def local_registry(work, *, htpasswd=None):
    name = "authenticated-registry" if htpasswd else "registry"
    configuration = work / f"{name}.json"
    settings = {
        "version": 0.1,
        "log": {"level": "info", "formatter": "json"},
        "storage": {"filesystem": {"rootdirectory": str(work / name)}},
        "http": {"addr": "127.0.0.1:0"},
    }
    if htpasswd:
        settings["auth"] = {"htpasswd": {"realm": "synthetic", "path": str(htpasswd)}}
    configuration.write_text(json.dumps(settings))
    return listening(
        ["registry", "serve", str(configuration)],
        work / f"{name}.log",
        expected_status=401 if htpasswd else 200,
    )


def local_oranc(log_path):
    # With --listen 127.0.0.1:0 oranc only reports port zero in its log.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        command = ["oranc", "server", "--no-ssl", "--listen", f"127.0.0.1:{port}"]
    return listening(command, log_path, oranc_port=port)


@contextmanager
def http_server(handle_get):
    class Handler(BaseHTTPRequestHandler):
        do_GET = handle_get

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def build_gate():
    entered, release = threading.Event(), threading.Event()

    def wait(request):
        entered.set()
        request.send_response(200 if release.wait(240) else 504)
        request.end_headers()

    with http_server(wait) as url:
        try:
            yield url + "/continue", entered, release
        finally:
            release.set()


def one_time_key(state, secret):
    path = state / "cache/signing-key.once"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=False)
    path.write_bytes(secret.read_bytes())
    return path


def publishing(state, inventory, *, secret, **settings):
    return cache.publishing(
        state, signing_key_file=one_time_key(state, secret), configuration=settings | {"inventory": inventory},
    )


@contextmanager
def interrupted_download(origin):
    """Serve real cache metadata, then close each NAR response halfway through."""
    interruptions = []

    def interrupt(request):
        auth = request.headers.get("Authorization")
        headers = {"Authorization": auth} if auth else {}
        with urlopen(Request(origin + request.path, headers=headers), timeout=30) as response:
            content = response.read()
            request.send_response(response.status)
            for name, value in response.headers.items():
                if name.lower() not in ("transfer-encoding", "connection", "content-length"):
                    request.send_header(name, value)
        request.send_header("Content-Length", str(len(content)))
        request.end_headers()
        if request.path.startswith("/nar/"):
            interruptions.append(request.path)
            content = content[: len(content) // 2]
        request.wfile.write(content)

    with http_server(interrupt) as url:
        yield url, interruptions


def fixture_publisher(state, settings, secret, outputs, excluded=()):
    inventory = {"outputs": outputs, "derivations": [], "excluded": excluded}
    key = cache.consume_signing_key_file(one_time_key(state, secret))
    return cache.Publisher(state, settings | {"inventory": inventory}, signing_key=key)


def oranc_push(registry, repository, *, path=None, **credentials):
    command = ["oranc", "push", "--registry", registry, "--repository", repository, "--no-ssl"]
    if path is None:
        run([*command, "initialize", "--priority", "41"], env=os.environ | credentials)
    else:
        run([*command, "--no-closure"], input=(path + "\n").encode(), env=os.environ | credentials)


def authenticated_recovery(work, entry, inventory, publisher_settings, target_uri, secret,
                           shared_secret, shared_public, proxy_port, proxy_log):
    username, password = "synthetic", "synthetic-cache-token"
    credentials = {
        "ORANC_USERNAME": username,
        "ORANC_PASSWORD": password,
        "ORANC_SIGNING_KEY": shared_secret.read_text().strip(),
    }
    htpasswd = work / "htpasswd"
    htpasswd.write_text(
        "synthetic:$2y$05$.NdRFJroQ.3tRrXEUgXFgu9kRotvL5mnO58wyQmtOgaveSjL5z8Gq\n"
    )
    netrc = work / "netrc"
    netrc.write_text(f"machine 127.0.0.1\nlogin {username}\npassword {password}\n")
    netrc.chmod(0o600)
    output_path = entry["outputs"][0]
    with local_registry(work, htpasswd=htpasswd) as (_, port):
        registry = f"127.0.0.1:{port}"
        origin = f"http://127.0.0.1:{proxy_port}/{registry}/synthetic/source"
        run(["nix", "build", "--no-link", entry["drv"] + "^*"])
        content = Path(output_path).read_bytes()
        oranc_push(registry, "synthetic/source", **credentials)
        oranc_push(registry, "synthetic/source", path=output_path, **credentials)
        run(["nix-store", "--delete", output_path])
        config = os.environ.get("NIX_CONFIG", "") + f"\nnetrc-file = {netrc}\n"
        config += (
            f"trusted-public-keys = {shared_public} {publisher_settings['public_key']}\n"
            "extra-trusted-public-keys =\n"
        )
        with patch.dict(os.environ, {"NIX_CONFIG": config}):
            # 1. Authenticated upstream substitution preserves verified signature and skips re-upload.
            auth_dedup_state = work / "auth-dedup"
            run(["nix", "copy", "--from", origin, output_path])
            assert Path(output_path).read_bytes() == content
            dedup_pub = fixture_publisher(auth_dedup_state, publisher_settings, secret, [output_path])
            dedup_pub.phase = "auth-dedup"
            dedup_pub.discover([output_path])
            assert not dedup_pub.pending, "authenticated upstream hit should not be re-uploaded"
            dedup_events = read_records(auth_dedup_state / "timings.jsonl")
            assert dedup_events[-1]["upstreamHits"] == 1, dedup_events

            # 2. Interrupted NAR download falls back to local build and publishes to target.
            run(["nix-store", "--delete", output_path])
            state = work / "recovery"
            with (
                interrupted_download(origin) as (uri, interruptions),
                publishing(state, inventory, secret=secret, **publisher_settings) as publisher,
                patch.dict(os.environ, NIX_CONFIG=config + f"substituters = {uri}\nextra-substituters =\n"
                           "fallback = true\ndownload-attempts = 1\n"),
            ):
                run_build([entry], state=state, phase="dependencies")
                publisher.checkpoint("recovery", finish=True)
                target = events_of_kind(state, "target")[-1]
                assert interruptions and target["source"] == "executed" and target["success"], (interruptions, target)
                checks.expect(target["restoreSeconds"] is not None and target["restoreSeconds"] >= 0, "metrics")
                checks.expect(target["buildSeconds"] is not None and target["buildSeconds"] >= 0, "metrics")
                assert Path(output_path).read_bytes() == content
                assert output_path in json.loads((state / "published-paths.json").read_text())
                verify(target_uri, [output_path], publisher_settings["public_key"])

        logs = [
            proxy_log,
            work / "authenticated-registry.log",
            state / "publisher.log",
            state / "timings.jsonl",
            *(state / "logs").rglob("*.log"),
        ]
        for path in logs:
            text = path.read_text()
            assert password not in text
            assert base64.b64encode(f"{username}:{password}".encode()).decode() not in text
    netrc.unlink()


def check_upgrade_cache(work, entry, strict, secret, public, private_output):
    """A VM verdict must survive both a runner handoff and a signed cache hit."""
    candidate = {"head": "a" * 40, "lane": "fixture", "scope": "default"}
    manifest = {
        "scope": candidate["scope"],
        "roots": [entry["drv"]],
        "upgrade": {
            "head": candidate["head"], "lane": candidate["lane"],
            "prechecks": {},
            "warnings": {entry["name"]: ["Fixture warning"]},
        },
        "groups": [{"name": "suite", "vm": "nixos", "entries": [entry]}],
    }

    def runner(name):
        state = work / name
        (state / "update").mkdir(parents=True)
        (state / "update/update.json").write_text(json.dumps(candidate))
        (state / "manifest.json").write_text(json.dumps(manifest))
        if name != "vm":
            report.record(state, {
                "kind": "phase", "phase": "evaluate", "returncode": 0, "seconds": 0, "prechecks": {},
            })
        report.record(state, {
            "attr": entry["name"], "drvPath": entry["drv"], "outputs": {"out": entry["outputs"][0]},
            "extraValue": {"warnings": ["Fixture warning"]},
        }, "evaluation.jsonl")
        return state

    uri = (work / "verdict-cache").as_uri()
    config = f"substituters = {uri}\ntrusted-public-keys = {public}\nrequire-sigs = true\n"
    with patch.dict(os.environ, {"NIX_CONFIG": config, "GITHUB_OUTPUT": ""}):
        coordinator = runner("coordinator")
        vm = runner("vm")
        assert build.plan_vms(state=coordinator)["uncachedGroups"] == ["suite"]
        assert report.run_phase(vm, "instantiate-suite", ["nix-store", "--query", "--outputs", entry["drv"]]) == 0
        build.build_group(state=vm, group_name="suite")
        source = vm / "timings-suite.jsonl"
        (vm / "timings.jsonl").rename(source)
        report.merge_timings(coordinator, [source])
        output, = entry["outputs"]

        # A bound socket with no listener refuses connections before any registry request.
        with socket.socket() as endpoint, patch.object(cache.urllib.request, "getproxies", return_value={}):
            endpoint.bind(("127.0.0.1", 0))
            registry = f"127.0.0.1:{endpoint.getsockname()[1]}"
            target = f"http://127.0.0.2:37515/{registry}/fixture/cache"
            private_uri = f"http://127.0.0.2:37515/{registry}/fixture/private"
            offline = manifest | {"cache": {
                "mode": "incremental", "registry": registry, "repository": "fixture/cache",
                "targetUri": target, "readSubstituters": [uri, target, private_uri],
                "publicKey": public, "trustedPublicKeys": [public],
                "private": {
                    "registry": registry, "repository": "fixture/private",
                    "targetUri": private_uri, "publicKey": public,
                },
            }}
            mixed = offline["cache"] | {"targetUri": uri, "readSubstituters": [uri, private_uri]}
            (coordinator / "manifest.json").write_text(json.dumps(manifest | {"cache": mixed}))
            (coordinator / "oranc.netrc").write_text("machine 127.0.0.2 login fixture password fixture\n")
            cache.probe_target(coordinator)
            assert cache.configure_client(coordinator, publish=True) == [uri]
            assert not cache.target_unreachable(coordinator, manifest | {"cache": mixed})
            (coordinator / "manifest.json").write_text(json.dumps(offline))
            cache.probe_target(coordinator)
            assert cache.configure_client(coordinator, publish=True) == [uri]
            with patch.dict(os.environ, {
                "ORANC_USERNAME": "fixture", "ORANC_PASSWORD": "fixture",
            }):
                cache.initialize_targets(coordinator, signing_key_file=one_time_key(coordinator, secret))
                with publishing(
                    coordinator, {
                        "outputs": [output], "derivations": [], "excluded": [private_output],
                        "private": {"outputs": [private_output], "derivations": [], "excluded": []},
                    },
                    secret=secret, registry=registry, repository="fixture/cache",
                    public_key=public, trusted_public_keys=[public],
                ):
                    pass
        assert not (coordinator / "published-paths.json").exists()
        assert not (coordinator / "private-published-paths.json").exists()
        events = read_records(coordinator / "timings.jsonl")
        assert {e["tier"] for e in events if e.get("dryRun") and e["paths"] == 1} == {"public", "private"}
        report.verify_results(coordinator)
        summary = render(coordinator)
        assert "### Upgrade warnings" in summary and "Fixture warning" in summary and "Registry unreachable" in summary
        missing = read_records(coordinator / "timings.jsonl")
        (coordinator / "timings.jsonl").write_text("".join(
            json.dumps(e) + "\n" for e in missing
            if not (e["kind"] == "cache-checkpoint" and e.get("tier") == "private")
        ))
        with expect_error(RuntimeError, "Missing cache publication checkpoint", "private"):
            report.verify_results(coordinator)
        next(e for e in missing if e["kind"] == "target").pop("upgradeResult")
        (coordinator / "timings.jsonl").write_text("".join(json.dumps(e) + "\n" for e in missing))
        with expect_error(ValueError, entry["name"]):
            report.verify_results(coordinator)

        run(["nix", "copy", "--to", f"{uri}?secret-key={secret}&compression=none", output])
        run(["nix-store", "--delete", output])
        for name, source in [("restored", "cache restored"), ("local", "local reuse")]:
            state = runner(name)
            assert build.plan_vms(state=state)["cachedGroups"] == ["suite"]
            report.verify_results(state)
            events = read_records(state / "timings.jsonl")
            assert report.current_vm_results(manifest, events, "candidate")[0]["source"] == source
            assert "Fixture warning" in render(state)

        strict_state = work / "strict-warning"
        strict_state.mkdir()
        strict["rawCheck"] = entry
        (strict_state / "manifest.json").write_text(json.dumps({
            "groups": [{"name": "suite", "vm": "nixos", "entries": [strict]}],
        }))
        run(["nix-store", "--delete", output])
        with expect_error(subprocess.CalledProcessError):
            build.plan_vms(state=strict_state)
        assert valid_paths([output]) == {output}
        with expect_error(RuntimeError):
            build.build_group(state=strict_state, group_name="suite")
        log, = (strict_state / "logs/candidate/suite").glob("*.log")
        assert "Fixture warning" in log.read_text()


@contextmanager
def expect_error(error_type, *messages):
    try:
        yield
    except error_type as error:
        assert all(text in str(error) for text in messages), error
    else:
        raise AssertionError(f"Expected {error_type.__name__} containing {messages!r}")


def check_nar_hash():
    sri = "sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU="
    nix32 = "sha256:0mdqa9w1p6cmli6976v4wi0sw9r4p5prkj7lzfd1877wk11c9c73"
    with patch.object(cache, "output", wraps=cache.output) as convert:
        assert cache.normalize_nar_hash(nix32) == nix32
        assert cache.normalize_nar_hash(sri) == nix32
        assert cache.normalize_nar_hash(sri) == nix32
        convert.assert_called_once()
    for invalid in (nix32[:-1] + "e", sri + "!", "sha256-YQ=="):
        with expect_error(ValueError):
            cache.normalize_nar_hash(invalid)


def check_signing_key(state):
    state.mkdir()
    secret = state / "fixture"
    secret.write_text("fixture-key\n")
    once = one_time_key(state, secret)
    with patch.dict(os.environ, {"ORANC_SIGNING_KEY": ""}), expect_error(RuntimeError, "os.environ"):
        cache.consume_signing_key_file(once)
    with patch.object(cache, "output", return_value="") as config:
        cache.verify_build_isolation(euid=1000)
        config.assert_not_called()
        with patch.object(cache.os, "geteuid", return_value=0), expect_error(RuntimeError, "nixbld"):
            cache.consume_signing_key_file(once)
        config.assert_called_once_with(["nix", "config", "show", "build-users-group"])
        config.return_value = "nixbld"
        cache.verify_build_isolation(euid=0)
    assert once.exists()
    assert cache.consume_signing_key_file(once) == "fixture-key"
    assert not once.exists() and "ORANC_SIGNING_KEY" not in os.environ
    one_time_key(state, secret).chmod(0o640)
    with expect_error(RuntimeError, "0600"):
        cache.consume_signing_key_file(once)
    assert not once.exists()
    once.symlink_to(secret)
    with expect_error(RuntimeError, "regular file"):
        cache.consume_signing_key_file(once)
    assert secret.read_text() == "fixture-key\n"
    once.unlink()
    one_time_key(state, secret)
    info = Mock(st_mode=once.stat().st_mode, st_uid=1, st_gid=0)
    with patch.object(cache.os, "fstat", return_value=info), expect_error(RuntimeError, "root:root"):
        cache.consume_signing_key_file(once, require_root_owner=True)


def check_ghcr_visibility():
    requests, responses = [], deque()

    def respond(request):
        requests.append((request.path, request.headers))
        status, payload = responses.popleft()
        request.send_response(status)
        if status == 302:
            request.send_header("Location", "/redirect")
        request.end_headers()
        request.wfile.write(json.dumps(payload).encode())

    check = cache.assert_ghcr_repository_private
    repo = "fixture/cache/nested"
    private = {"visibility": "private"}
    with http_server(respond) as url, patch.dict(os.environ, GITHUB_API_URL=url + "/api/", ORANC_PASSWORD="", GITHUB_TOKEN=""):
        with expect_error(RuntimeError, "token"):
            check(repo)
        with expect_error(RuntimeError, "GHCR"):
            check("owner/../name", token="fixture")
        with expect_error(TimeoutError, "deadline"):
            check(repo, token="fixture", deadline=time.monotonic() - 1)
        assert not requests
        responses.extend([(200, private), (404, {}), (200, private)])
        os.environ["GITHUB_TOKEN"] = "fallback"
        check(repo)
        os.environ["ORANC_PASSWORD"] = "registry"
        check(repo)
        assert [path for path, _ in requests] == [
            f"/api/{kind}/fixture/packages/container/cache%2Fnested" for kind in ("users", "users", "orgs")
        ]
        for (_, headers), token in zip(requests, ("fallback", "registry", "registry"), strict=True):
            assert headers["Authorization"] == f"Bearer {token}"
            assert headers["Accept"] == "application/vnd.github+json"
            assert headers["X-GitHub-Api-Version"] == "2022-11-28"
            assert headers["User-Agent"] == "nix-ci"
        for status, payload in [(200, {"visibility": "public"}), (302, private), (403, {})]:
            requests.clear()
            responses.append((status, payload))
            with expect_error(RuntimeError, "GitHub Packages"):
                check(repo, token="explicit")
            assert len(requests) == 1 and requests[0][1]["Authorization"] == "Bearer explicit"


def check_failed_drain(state, secret, public):
    """A final upload timeout must preserve the original build failure and earlier receipts."""
    cache.atomic_json(state / "manifest.json", {"cache": {"repository": "fixture/cache", "publicKey": public}})
    paths = [f"/nix/store/fixture-{i:02}" for i in range(67)]
    attempts = []

    def push(command, *, input, env, timeout, **kwargs):
        assert command[:2] == ["oranc", "push"] and env["ORANC_SIGNING_KEY"] == secret.read_text().strip()
        assert not (state / "cache/post-build-hook").exists()
        assert 0 < timeout <= min(cache.PUSH_TIMEOUT_SECONDS, cache.FINALIZE_DRAIN_SECONDS)
        attempts.append((input.splitlines(), command[-1]))
        if len(attempts) == 2:
            raise subprocess.TimeoutExpired(command, timeout)
        return subprocess.CompletedProcess(command, 0)

    with (
        redirect_stderr(io.StringIO()),
        expect_error(RuntimeError, "primary build failure"),
        patch.object(cache.subprocess, "run", wraps=subprocess.run) as commands,
        cache.publishing(state, signing_key_file=one_time_key(state, secret)) as publisher,
    ):
        with publisher.lock:
            commands.side_effect = push
            target = publisher.publishers["public"]
            target.next_background_upload = float("inf")
            target.pending.update({path: {"narSize": 1} for path in paths})
        raise RuntimeError("primary build failure")
    assert attempts == [(paths[:64], "4"), (paths[64:], "3")]
    assert json.loads((state / "published-paths.json").read_text()) == paths[:64]
    assert json.loads((state / "cache/status.json").read_text())["result"] == "failure"
    assert events_of_kind(state, "cache-upload")[-1]["timedOut"]
    assert events_of_kind(state, "cache-checkpoint")[-1]["returncode"] == 1
    log = (state / "publisher.log").read_text()
    assert "TimeoutError" in log and secret.read_text().strip() not in log


def check_cache_config(work):
    settings = json.loads(run([
        "nix", "eval", "--store", "dummy://", "--impure", "--json", "--expr", """
        let
          inherit (import ./infra/nix/cache.nix) mkCacheConfig;
          inherit (import ./infra/nix/ci.nix {}) mkProject;
          target = { repository = "fixture/public"; publicKey = "public"; };
          privateTarget = { repository = "fixture/private"; publicKey = "private"; };
          single = mkCacheConfig { inherit target; };
          dual = mkCacheConfig { inherit target privateTarget; };
          project = mkProject {
            flake = ./.;
            lockFile = null;
            inputs = {};
            update = {};
            cacheConfig = dual;
            scopes = {
              default = { build = {}; cachePolicy = {}; };
              custom = {
                build = {};
                cachePolicy = {};
                cacheConfig = builtins.removeAttrs single [ "privateTarget" ];
                privateCacheIdentity = privateTarget;
              };
              publicOnly = { build = {}; cachePolicy = {}; privateCacheIdentity = null; };
              public = { build = {}; cachePolicy = {}; cacheConfig = single; };
            };
          };
        in {
          inherit single dual;
          caches = builtins.mapAttrs (_: s: s.cache) project.metadata.scopes;
        }
        """,
    ], cwd=ROOT))
    dual, single = settings["dual"], settings["single"]
    assert single["privateTarget"] is None and not settings["caches"]["public"].get("private")
    assert not settings["caches"]["publicOnly"].get("private")
    assert settings["caches"]["publicOnly"]["readSubstituters"] == settings["caches"]["public"]["readSubstituters"]
    assert dual["privateTarget"] == {
        "registry": "ghcr.io", "repository": "fixture/private", "publicKey": "private",
    }
    assert dual["public"]["settings"]["substituters"] == single["public"]["settings"]["substituters"]
    assert all(uri.startswith("https://") for uri in dual["public"]["settings"]["substituters"])
    for scope, host in (("ci", "127.0.0.2"), ("local", "127.0.0.1")):
        uri = f"http://{host}:37515/ghcr.io/fixture/private"
        assert single[scope]["privateUri"] is None
        assert dual[scope]["privateUri"] == uri and dual[scope]["uri"] == single[scope]["uri"]
        assert uri in dual[scope]["uris"] and uri in dual[scope]["settings"]["substituters"]
        assert "private" in dual[scope]["settings"]["trusted-public-keys"]
    assert settings["caches"]["default"] == settings["caches"]["custom"]
    assert settings["caches"]["default"]["private"] == {**dual["privateTarget"], "targetUri": dual["ci"]["privateUri"]}

    config_home = work / "config"
    for name in ("", ".", "..", "../escape", "sub/fragment", "a b", "a\tb", "a\nb", "a\x1fb", "a\x7fb"):
        result = subprocess.run(
            ["bash", str(ROOT / "infra/scripts/nix-cache.sh"), "install", "--fragment-name", name,
             "--config-file", str(ROOT / "nix/cache-config.nix")],
            env=os.environ | {"XDG_CONFIG_HOME": str(config_home)}, capture_output=True, check=False,
        )
        assert result.returncode == 2 and not result.stdout and b"--fragment-name" in result.stderr
        assert not config_home.exists()


def check_publisher_startup(state, secret, public, other_public):
    state.mkdir()
    target = {"registry": "ghcr.io", "repository": "fixture/public", "publicKey": public}
    private = target | {"repository": "fixture/private", "publicKey": other_public}
    (state / "manifest.json").write_text(json.dumps({"cache": target | {"private": private}}))
    with expect_error(RuntimeError, "private cache public key"):
        cache.initialize_targets(state, signing_key_file=one_time_key(state, secret), skip_initialize=True)
    with (
        redirect_stderr(io.StringIO()), expect_error(RuntimeError, "ORANC_SIGNING_KEY"),
        cache.publishing(state, signing_key_file=one_time_key(state, secret)),
    ):
        raise AssertionError("Started a publisher with a mismatched private key")
    assert json.loads((state / "cache/status.json").read_text())["result"] == "failure"
    assert not (state / "cache/post-build-hook").exists()

    private["publicKey"] = public
    manifest = {"cache": target | {"private": private}}
    cache.atomic_json(state / "manifest.json", manifest)
    restricted = cache.Publisher(
        state, cache.build_publisher_configuration(manifest), tier="private",
        signing_key=cache.consume_signing_key_file(one_time_key(state, secret)),
    )
    restricted.pending["/nix/store/restricted"] = {"narSize": 1}
    with (
        patch.object(cache, "assert_ghcr_repository_private", side_effect=RuntimeError("visibility denied")) as check,
        patch.object(cache.subprocess, "run") as push,
    ):
        with expect_error(RuntimeError, "visibility denied"):
            restricted.upload(drain=True)
        assert check.call_args.args == ("fixture/private",)
        push.assert_not_called()
        assert not restricted.visibility_verified and not restricted.published

    cache.atomic_json(state / "manifest.json", {
        "cache": target | {"mode": "incremental"},
        "groups": [{"name": "suite", "vm": "nixos", "entries": []}],
    })
    for args in (["cache", "initialize", "--skip-initialize"], ["run-groups", "--plan-vms", str(state / "plan")],
                 ["build", "--group", "suite"]):
        once = one_time_key(state, secret)
        output = run([
            "nix-ci", "--state", str(state), *args, "--signing-key-file", str(once),
            *([] if args[0] == "cache" else ["--publish"]),
        ])
        assert not once.exists()
        if args[0] == "run-groups":
            assert json.loads(output) == json.loads((state / "plan").read_text()) == {
                "cachedGroups": [], "uncachedGroups": ["suite"],
            }
    assert [e["phase"] for e in read_records(state / "timings.jsonl") if e["kind"] == "cache-checkpoint"] == [
        "publish-dependencies", "publish-suite",
    ]
    for args in (["cache", "start"], ["cache", "initialize"], ["run-groups", "--publish"]):
        invalid = subprocess.run(["nix-ci", "--state", str(state), *args], capture_output=True, check=False)
        assert invalid.returncode == 2 and invalid.stderr and not invalid.stdout

    with cache.publishing(state, signing_key_file=one_time_key(state, secret)) as publisher:
        assert publisher.thread.is_alive() and publisher.thread.daemon
    assert not publisher.thread.is_alive()
    with expect_error(RuntimeError, "already finished"):
        publisher.checkpoint("late", finish=True)
    with (
        redirect_stderr(io.StringIO()),
        patch.object(cache, "collect_queue", side_effect=RuntimeError("background failure")),
        expect_error(RuntimeError, "background failure"),
        cache.publishing(state, signing_key_file=one_time_key(state, secret)) as publisher,
    ):
        assert publisher.stop_event.wait(5)
    assert "background failure" in (state / "publisher.log").read_text()
    assert json.loads((state / "cache/status.json").read_text())["result"] == "failure"
    assert not (state / "cache/post-build-hook").exists() and not publisher.thread.is_alive()


def check_runner(state, bootstrap, secret, public):
    """Run host and container commands against temporary mounts and the real Nix store."""
    archive = state / "archive"
    archive.mkdir(parents=True)
    (state / "cache").mkdir()
    (state / "build").mkdir()
    (state / "bin").mkdir()
    for tool in ("nix", "python3", "jq", "cat", "find", "rm", "chown", "chmod", "stat", "mktemp"):
        (state / "bin" / tool).symlink_to(shutil.which(tool))
    (state / "tools").write_text(str(state))
    (state / "oranc-root").write_text(bootstrap["path"])
    (state / "manifest.json").write_text(json.dumps({"cache": {"mode": "incremental"}}))
    (state / "nix.conf").write_text(
        f"require-sigs = true\nbuild-users-group = nixbld\ntrusted-public-keys = {public}\n"
    )
    docker = state / "bin/docker"
    docker.write_text(r'''#!/usr/bin/env bash
set -euo pipefail
[[ ! -v ORANC_SIGNING_KEY && "$*" != *ORANC_SIGNING_KEY* ]]
case "$1" in
  run) [[ "$*" == *'--network none'* ]] ;;
  exec) [[ "$*" == *' builder bash '* ]] ;;
  *) exit 2 ;;
esac
for arg in "$@"; do
  case "$arg" in
    PUBLISH_CACHE=*|HOST_UID=*|HOST_GID=*|GROUP_NAME=*|SKIP_INITIALIZE=*) export "$arg" ;;
  esac
done
chown() {
  if [[ "$1" == 0:0 ]]; then
    [[ "$(stat -c %a "$2")" == 600 ]]
    return
  fi
  command chown "$@"
}
check_key() {
  [[ "$(stat -c %a "$1")" == 600 && "$(<"$EXPECTED_KEY_FILE")" == "$(<"$1")" ]]
}
nix() {
  if [[ "$1" == build ]]; then
    command nix build --no-link --print-out-paths "$BOOTSTRAP_DRV^*"
  else
    if [[ "$1 $2" == 'store sign' ]]; then
      check_key "$5"
      printf '%s' "$5" > "$NIX_CI_STATE/export-key-path"
    fi
    command nix "$@"
  fi
}
nix-ci() {
  key="$NIX_CI_STATE/cache/signing-key.once"
  if [[ "$*" == *--signing-key-file* ]]; then
    [[ "$*" == *"--signing-key-file $key"* || "$*" == *"--signing-key-file /ci/cache/signing-key.once"* ]]
    check_key "$key"
    if [[ -n ${FAIL_START:-} ]]; then exit 42; fi
    rm "$key"
    if [[ "$1" != cache ]]; then [[ "$*" == *--publish* ]]; fi
    echo signed >> "$NIX_CI_STATE/events"
  else
    [[ ! -e "$key" && ( "$1" == cache || "$*" != *--publish* ) ]]
  fi
  case "$1 $2" in
    "cache initialize") echo initialize >> "$NIX_CI_STATE/events" ;;
    "cache configure-client") ;;
    run-groups*)
      [[ "$*" == *"--mode non-vm --plan-vms /ci/vm-plan.json"* ]]
      echo stage1 >> "$NIX_CI_STATE/events"
      echo '{"uncachedGroups":[]}' > "$NIX_CI_STATE/vm-plan.json" ;;
    instantiate*) echo instantiate >> "$NIX_CI_STATE/events" ;;
    build*) [[ "$*" == *"--group suite"* ]]; echo stage2 >> "$NIX_CI_STATE/events" ;;
    *) exit 2 ;;
  esac
}
export -f nix nix-ci chown check_key
while [[ "$1" != bash ]]; do shift; done
shift 3
if [[ "${1:-}" == -c ]]; then
  script="$2"
  shift 2
else
  script="$(cat)"
  if [[ "$script" == *'server --listen'* ]]; then exit 0; fi
  if [[ "${1:-}" == -s ]]; then shift 2; fi
fi
script="$(sed -e "s|/ci/|$NIX_CI_STATE/|g" -e "s|/oranc-cache|$NIX_CI_ORANC_CACHE|g" \
    -e "s|/infra/ci|$NIX_CI_INFRA_DIR/ci|g" -e "s|find /build |find $NIX_CI_STATE/build |g" <<<"$script")"
bash -euo pipefail -c "$script" -- "$@"
''')
    docker.chmod(0o755)
    env = os.environ | {
        "PATH": f"{state}/bin:{os.environ['PATH']}", "GITHUB_OUTPUT": str(state / "output"),
        "NIX_IMAGE": "fixture", "NIX_CI_STATE": str(state), "NIX_CI_INFRA_DIR": str(ROOT / "infra"),
        "NIX_CI_CONTAINER": "builder", "EXPECTED_KEY_FILE": str(secret), "NIX_CI_STORE_VOLUME": "store",
        "NIX_CI_PROJECT_DIR": str(ROOT), "NIX_CI_ORANC_CACHE": str(archive), "ORANC_CACHE_MAX_BYTES": "1048576",
        "NIX_CI_FLAKE_REF": "fixture", "NIX_CI_SYSTEM": "x86_64-linux", "BOOTSTRAP_DRV": bootstrap["drv"],
        "NIX_USER_CONF_FILES": str(state / "nix.conf"), "NIX_CONFIG": "substituters =",
        "ORANC_USERNAME": "fixture", "ORANC_PASSWORD": "fixture", "ORANC_SIGNING_KEY": "", "GITHUB_REF": "",
    }
    runner = ["bash", str(ROOT / "infra/ci/runner.sh")]
    signed = env | {"ORANC_SIGNING_KEY": secret.read_text().strip()}
    runtime = [*runner, "start-runtime", "--read-only"]
    run(runtime, env=env)
    run([*runner, "export-oranc"], env=env)
    assert not list(archive.iterdir())
    run(["nix", "copy", "--to", archive.as_uri(), bootstrap["path"]])
    run(["nix-store", "--delete", bootstrap["path"]])
    run(runtime, env=env)
    assert not list(archive.iterdir()) and Path(bootstrap["path"]).exists()
    run([*runner, "export-oranc"], env=signed)
    assert not Path((state / "export-key-path").read_text()).exists()
    assert "ready=true" in (state / "output").read_text()
    verify(archive.as_uri(), [bootstrap["path"]], public)
    run(["nix-store", "--delete", bootstrap["path"]])
    run(runtime, env=env)
    with patch.dict(os.environ, env):
        assert cache.closure_signed(bootstrap["path"])
    run([*runner, "export-oranc"], env=env)
    assert (state / "output").read_text().count("ready=true") == 2

    stage = [*runner, "run-stage1"]
    events = state / "events"
    assert subprocess.run(stage, check=False, env=signed | {"FAIL_START": "1"}).returncode == 42
    once = state / "cache/signing-key.once"
    assert not once.exists() and not events.exists()
    run([*runner, "start-runtime", "--skip-initialize"], env=signed)
    run(stage, env=signed)
    run([*runner, "run-vm-group"], env=signed | {"GROUP_NAME": "suite"})
    assert events.read_text().splitlines() == [
        "signed", "initialize", "signed", "stage1", "instantiate", "signed", "stage2",
    ]
    events.unlink()
    run(stage, env=signed | {"GITHUB_REF": "refs/heads/topic", "NIX_CI_DEFAULT_BRANCH": "main"})
    assert events.read_text().splitlines() == ["stage1"] and not once.exists()


def check_build_diagnostics(state):
    first = "Cannot build 'first.drv'.\n" + "错" * 4000 + "\nfirst assertion"
    second = "Cannot build 'second.drv'.\n" + "x" * 9000 + "\nsecond assertion"
    dependent = "Cannot build 'dependent.drv'.\nReason: 2 dependencies failed."
    detail = build.build_diagnostic([first, second, first, dependent, "build of 'all.drv' failed"])
    assert len(detail.encode()) <= 8192 and "[truncated]" in detail
    for name in ("first", "second"):
        assert detail.count(f"{name}.drv") == 1 and f"{name} assertion" in detail
    assert "dependent.drv" not in detail and "all.drv" not in detail

    legacy = "\x1b[31mlegacy error\x1b[0m\r\n```\n</pre>\n::warning::unsafe\n##[error]unsafe"
    for revision, phase, message, extra in [
        ("baseline", "dependencies", legacy, {}),
        ("candidate", "private", "progress only", {}),
        ("candidate", "dependencies", "early notification", {"diagnostic": detail}),
    ]:
        context = {"pass": revision, "phase": phase, "attempt": "one", "log": f"logs/{revision}/{phase}/one.log"}
        report.record(state, {**context, "kind": "build-start", "started": "2026-01-01T00:00:00Z"})
        report.record(state, {**context, "kind": "build-error", "message": message, "time": "2026-01-01T00:00:01Z"})
        report.record(state, {**context, "kind": "build", "seconds": 2, "returncode": 1, **extra})

    head = render(state).split("### Nix build groups")[0]
    assert "legacy error" in head and "progress only" in head and "early notification" not in head
    assert "first assertion" in head and "second assertion" in head and context["log"] in head
    assert "&lt;/pre&gt;" in head and not any(token in head for token in ("\x1b", "\r", "::warning::", "##["))

    retry = {**context, "attempt": "two", "log": "logs/candidate/dependencies/two.log"}
    report.record(state, {**retry, "kind": "build-start", "started": "2026-01-01T00:00:03Z"})
    report.record(state, {**retry, "kind": "build", "seconds": 1, "returncode": 0})
    head = render(state).split("### Nix build groups")[0]
    assert "first assertion" not in head and context["log"] not in head
    assert "legacy error" in head and "progress only" in head


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nixpkgs-input", choices=["nixpkgs", "nixpkgs-remote"], default="nixpkgs")
    args = parser.parse_args()

    with evaluate.sanitized_nixpkgs_env() as clean_env, patch.dict(os.environ, clean_env, clear=True):
        _run_suite(args)
    finish_precheck(checks)


def _run_suite(args):
    production_caches = json.loads(run([
        "nix", "eval", "--store", "dummy://", "--json", "--file", str(ROOT / "nix/cache-config.nix"),
        "--apply", "c: { inherit (c) publicSettings; localUri = c.local.uri; ciUri = c.ci.uri; }",
    ]))
    assert "https://cache.nixos.org" in production_caches["publicSettings"]["substituters"]
    assert production_caches["ciUri"].startswith("http://127.0.0.2:37515/")

    local_fragment = run(["bash", str(ROOT / "scripts/nix-cache.sh"), "print"]).decode()
    public_fragment = run(
        ["bash", str(ROOT / "scripts/nix-cache.sh"), "print", "--public-only"]
    ).decode()
    assert "http://127.0.0.1:37515/ghcr.io/hellodword/nixos-config-cache" in local_fragment
    assert "http://127.0.0.1:37515/" not in public_fragment
    assert "https://cache.nixos.org" in public_fragment

    # Verify mkPolicy excludes outer wrappers around license-restricted, extraRestricted, and extraExcluded payloads.
    wrapper_policy = json.loads(
        run([
            "nix",
            "eval",
            "--impure",
            "--json",
            "--expr",
            f"""
            let
              flake = builtins.getFlake ("git+file://" + toString {json.dumps(str(ROOT))});
              pkgs = import flake.inputs.{args.nixpkgs_input} {{
                system = "x86_64-linux";
                config.allowUnfree = true;
              }};
              lib = pkgs.lib;
              cacheLib = import {json.dumps(str(ROOT / "infra/nix/cache.nix"))};
              inner = pkgs.runCommand "synthetic-unfree-inner" {{
                meta.license = lib.licenses.unfree;
              }} "echo secret > $out";
              outer = pkgs.runCommand "synthetic-mit-wrapper" {{
                passthru.unwrapped = inner;
                meta.license = lib.licenses.mit;
              }} "ln -s ${{inner}} $out";
              extraInner = pkgs.runCommand "synthetic-extra-restricted-inner" {{
                meta.license = {{ free = false; }};
              }} "echo extra > $out";
              extraOuter = pkgs.runCommand "synthetic-extra-restricted-wrapper" {{
                passthru.unwrapped = extraInner;
                meta.license = {{ free = false; }};
              }} "ln -s ${{extraInner}} $out";
              excludedInner = pkgs.runCommand "synthetic-extra-excluded-inner" {{}} "echo excluded > $out";
              excludedOuter = pkgs.runCommand "synthetic-extra-excluded-wrapper" {{
                passthru.unwrapped = excludedInner;
              }} "ln -s ${{excludedInner}} $out";
              pol = cacheLib.mkPolicy {{
                inherit lib;
                flakeOutPath = "/nix/store/00000000000000000000000000000000-source";
                candidates = [ outer extraOuter excludedOuter ];
                extraRestricted = [ extraInner ];
                extraExcluded = [ excludedInner ];
              }};
              allExcluded = [ inner outer extraInner extraOuter excludedInner excludedOuter ];
              allRestricted = [ inner outer extraInner extraOuter ];
            in {{
              expectedOuts = map toString allExcluded;
              expectedDrvs = map (p: p.drvPath) allExcluded;
              expectedPrivate = map (p: p.drvPath) allRestricted;
              inherit (pol) excludedPaths excludedDerivations privateBuilds;
            }}
            """,
        ])
    )
    assert set(wrapper_policy["expectedOuts"]) <= set(wrapper_policy["excludedPaths"]), wrapper_policy
    assert set(wrapper_policy["expectedDrvs"]) <= set(wrapper_policy["excludedDerivations"]), wrapper_policy
    assert {item["drv"] for item in wrapper_policy["privateBuilds"]} == set(
        wrapper_policy["expectedPrivate"]
    ), wrapper_policy

    # Verify report.verify_results rejects missing/empty manifests and tracks duplicate-name distinct-drv entries.
    with tempfile.TemporaryDirectory(prefix="report-verify-contract-") as report_tmp:
        rroot = Path(report_tmp)
        check_cache_config(rroot)
        check_signing_key(rroot / "signing-key")
        check_ghcr_visibility()
        check_nar_hash()
        check_build_diagnostics(rroot / "diagnostics")
        state = rroot / "report"
        state.mkdir()
        with expect_error(RuntimeError, "manifest not found"):
            report.verify_results(state)
        cache.atomic_json(state / "manifest.json", {"groups": []})
        with expect_error(RuntimeError, "no required CI targets"):
            report.verify_results(state)

        entries = []
        for version, prefix in enumerate("ab", start=1):
            path = f"/nix/store/{prefix * 32}-vscode-{version}"
            entries.append({"name": "vscode", "drv": path + ".drv", "outputs": [path], "vm": False})
        group = {"name": "private", "vm": None, "kvm": False, "maxJobs": 1, "entries": entries}
        cache.atomic_json(state / "manifest.json", {"groups": [group]})
        for index in (1, 2):
            attempt = f"a{index}"
            base = {"pass": "candidate", "phase": "private", "attempt": attempt}
            started = f"2026-01-01T00:0{index}:00Z"
            report.record(state, base | {"kind": "build-start", "started": started, "log": f"logs/{attempt}.log"})
            for item in entries:
                ok = index == 2 or item != entries[0]
                report.record(state, base | item | {"kind": "target", "source": "executed" if ok else "failed", "success": ok})
            report.record(state, base | {"kind": "build", "started": started, "seconds": 1.0, "returncode": 0})
            if index == 1:
                with expect_error(RuntimeError, "vscode (aaaaaaaaaaaa)"):
                    report.verify_results(state)
        report.verify_results(state)

    with (
        tempfile.TemporaryDirectory(prefix="cache-integration-") as temporary,
        build_gate() as (gate_url, entered, release),
    ):
        work = Path(temporary)
        common_defs_nix = work / "common-defs.nix"
        common_defs_nix.write_text(
            '''{ pkgs }:
            let
              prefix = PREFIX;
              mkItem = suffix: content:
                pkgs.runCommand "${prefix}-${suffix}" {} ''
                  printf '%s' ${pkgs.lib.escapeShellArg content} > $out
                '';
              child = mkItem "child" "synthetic project content";
              large = mkItem "large" (builtins.concatStringsSep "" (builtins.genList (_: "data") 2048));
              largePeer = mkItem "large-peer" (builtins.concatStringsSep "" (builtins.genList (_: "peer") 1536));
              publicLocal = mkItem "public-local" "known public file cache signature";
              sharedOci = mkItem "shared-oci" "secondary OCI upstream cache hit";
              forgedSigned = mkItem "forged-signed" "locally signed with forged and rotated keys";
              buildInput = builtins.toFile "${prefix}-build-input" "build input";
              runtimeInput = mkItem "runtime-input" "runtime input";
              referencedLocal = pkgs.writeText "${prefix}-referenced-local" "runtime-referenced local config";
              source = mkItem "source" "synthetic restricted content";
              restricted = pkgs.runCommand "${prefix}-restricted" {} "cp ${source} $out";
              bundle = pkgs.runCommand "${prefix}-bundle" {} "cp ${restricted} $out";
              driver = pkgs.runCommand "${prefix}-driver" {} ''
                test -s ${child}
                ${pkgs.curl}/bin/curl --fail --max-time 240 GATE_URL
                printf ready > $out
              '';
              root = pkgs.runCommand "${prefix}-result" {} ''
                test "$(cat ${driver})" = ready
                test "$(cat ${buildInput})" = 'build input'
                printf '%s' '${child}; ${large}; ${largePeer}; ${publicLocal}; ${sharedOci}; ${forgedSigned}; ${runtimeInput}; ${referencedLocal}; prepared: ${bundle}' > $out
              '';
            in {
              inherit prefix mkItem child large largePeer publicLocal sharedOci forgedSigned buildInput runtimeInput referencedLocal source restricted bundle driver root;
            }
            '''
            .replace("PREFIX", json.dumps(work.name))
            .replace("GATE_URL", json.dumps(gate_url)),
            encoding="utf-8",
        )
        fixture_expr = (
            '''let
          pkgs = (builtins.getFlake ("git+file://" + toString ./.)).inputs.NIXPKGS_INPUT.legacyPackages.x86_64-linux;
          defs = import COMMON_DEFS { inherit pkgs; };
          inherit (defs) prefix mkItem child large largePeer publicLocal sharedOci forgedSigned buildInput runtimeInput referencedLocal source restricted bundle driver root;
          late = mkItem "late" "new result after registry interruption";
          recovered = pkgs.runCommand "${prefix}-recovered" {} ''
            printf 'result rebuilt after an interrupted cache download' > $out
          '';
          endPhaseItem = mkItem "end-phase" "end-of-phase publication payload";
          localOnly = pkgs.runCommandLocal "${prefix}-local-only" {} "printf 'standalone local wrapper' > $out";
          bootstrap = mkItem "bootstrap" "runtime ${localOnly}";
          vmDisk = pkgs.runCommand "${prefix}-vm-disk" { requiredSystemFeatures = [ "kvm" ]; } "printf disk > $out";
          vmLauncher = pkgs.runCommandLocal "${prefix}-vm-launcher" {} "ln -s ${vmDisk} $out";
          vmVerdict = pkgs.runCommand "${prefix}-vm-verdict" { requiredSystemFeatures = [ "kvm" "nixos-test" ]; } "printf pass > $out";
          strictVm = import ./tests/upgrade.nix {
            inherit pkgs;
            job = "upgradeVm";
            warnings.fixture = "Fixture warning";
          } (mode: pkgs.runCommand "${prefix}-upgrade-vm" {} ''
            mkdir -p "$out"
            ${pkgs.python3}/bin/python3 - "$out" <<'PY'
            import runpy, sys
            checks = runpy.run_path("${mode.module}")["checks"]
            checks.expect(False, "fixture")
            checks.write(sys.argv[1])
            PY
          '');
          upgradeVm = strictVm.upgrade;
          mediumRegular = mkItem "medium-regular" (builtins.concatStringsSep "" (builtins.genList (_: "m") 1024));
          tinyRegular = mkItem "tiny-regular" "t";
          innerPayload = builtins.toFile "${prefix}-inner-payload" "restricted inner payload";
          excludedWrapper = builtins.toFile "${prefix}-excluded-wrapper" "exec ${innerPayload}";
          failure = pkgs.runCommand "${prefix}-failed" {} ''
            mkdir -p $out/artifacts
            printf '{"fixture":"failed application network log"}' > $out/artifacts/network.json
            chmod 700 $out/artifacts
            chmod 600 $out/artifacts/network.json
            printf 'synthetic builder stdout\\n'
            printf 'synthetic builder stderr\\n' >&2
            exit 17
          '';
        in builtins.mapAttrs (_: value: { path = value.outPath; drv = value.drvPath; })
          { inherit child large largePeer late recovered endPhaseItem publicLocal sharedOci forgedSigned runtimeInput localOnly bootstrap referencedLocal vmDisk vmLauncher vmVerdict upgradeVm strictVm mediumRegular tinyRegular source restricted bundle driver root failure; }
          // {
            buildInput.path = buildInput;
            innerPayload.path = innerPayload;
            excludedWrapper.path = excludedWrapper;
            curlBin = { path = "${pkgs.curl}"; drv = pkgs.curl.drvPath; };
          }
        '''
            .replace("NIXPKGS_INPUT", args.nixpkgs_input)
            .replace("COMMON_DEFS", json.dumps(str(common_defs_nix)))
        )
        fixture = json.loads(
            run(
                ["nix", "eval", "--no-update-lock-file", "--impure", "--json", "--expr", fixture_expr],
                cwd=ROOT,
            )
        )

        # Verify evaluation failure handling with exit 0 from nix-eval-jobs.
        evaluation_state = work / "evaluation"
        expression = '{ valid = import ' + fixture["child"]["drv"] + '; broken = throw "synthetic evaluation failure"; }'
        with expect_error(RuntimeError, "broken"):
            evaluate.evaluate_jobs(
                ["nix-eval-jobs", "--workers", "1", "--max-memory-size", "512", "--impure", "--expr", expression],
                {"valid", "broken"}, evaluation_state, cwd=ROOT,
            )
        rows = read_records(evaluation_state / "evaluation.jsonl")
        assert any(row.get("attr") == "broken" and row.get("error") for row in rows)
        assert any(row.get("attr") == "valid" and row.get("drvPath") for row in rows)

        def entry(name, **kwargs):
            return {"name": name, "drv": fixture[name]["drv"], "outputs": [fixture[name]["path"]], **kwargs}

        def fixture_inventory(inventory):
            return inventory | {
                key: [p for p in inventory[key] if f"-{work.name}-" in p]
                for key in ("outputs", "derivations")
            }

        state = work / "metrics"
        test = entry("root", vm=True)
        dependency_names = ("bundle", "driver", "child", "large", "largePeer", "publicLocal", "sharedOci", "forgedSigned")
        dependencies = [entry(name) for name in dependency_names]
        roots = ("root", "localOnly", "vmLauncher", "vmVerdict", "late", "recovered", "endPhaseItem")
        manifest = {
            "roots": [fixture[name]["drv"] for name in roots],
            "groups": [
                {"name": "dependencies", "vm": None, "kvm": False, "maxJobs": 2, "entries": dependencies},
                {"name": "vm-fixture", "vm": "nixos", "kvm": False, "maxJobs": 1, "entries": [test]},
            ],
            "cache": {
                "excludedPaths": [fixture[name]["path"] for name in ("source", "restricted")],
                "excludedDerivations": [fixture["restricted"]["drv"]],
                "bundles": [fixture["bundle"]["drv"]],
            },
        }
        state.mkdir()
        (state / "manifest.json").write_text(json.dumps(manifest))

        inventory = cache.prepare_inventory(manifest)
        assert {fixture[name]["path"] for name in ("source", "restricted", "bundle")} <= set(
            inventory["excluded"]
        )
        assert fixture["vmVerdict"]["path"] in inventory["outputs"]
        assert {
            fixture[name]["path"]
            for name in ("localOnly", "referencedLocal", "vmLauncher", "vmDisk")
        }.isdisjoint(inventory["outputs"])
        inventory = fixture_inventory(inventory)

        try:
            # Seed external build tools, upstream caches, and local signature fixtures.
            run([
                "nix",
                "build",
                "--no-link",
                fixture["curlBin"]["drv"] + "^bin",
                *[
                    fixture[name]["drv"] + "^out"
                    for name in ("publicLocal", "sharedOci", "forgedSigned", "localOnly")
                ],
            ])

            os.environ["XDG_CACHE_HOME"] = str(work / "nix-client-cache")
            hermetic_nix_conf_dir = work / "system-nix-conf"
            hermetic_nix_conf_dir.mkdir(parents=True, exist_ok=True)
            (hermetic_nix_conf_dir / "nix.conf").write_text(
                "experimental-features = nix-command flakes\n"
                "sandbox = true\n"
                "sandbox-fallback = true\n"
                "require-sigs = true\n"
            )
            os.environ["NIX_CONF_DIR"] = str(hermetic_nix_conf_dir)

            def signing_key(name):
                key = work / (name + ".secret")
                key.touch(mode=0o600)
                key.write_bytes(run(["nix", "key", "generate-secret", "--key-name", name]))
                return key

            def key_pair(name):
                key = signing_key(name)
                return key, cache.output(["nix", "key", "convert-secret-to-public"], input=key.read_text())

            secret, public = key_pair("synthetic-target-1")
            upstream_secret, upstream_public = key_pair("synthetic-public-1")
            shared_secret, shared_public = key_pair("synthetic-shared-oci-1")
            check_runner(work / "runner", fixture["bootstrap"], secret, public)
            check_publisher_startup(work / "startup", secret, public, upstream_public)
            check_failed_drain(work / "drains", secret, public)
            check_upgrade_cache(
                work, entry("upgradeVm", vm=True), entry("strictVm", vm=True),
                upstream_secret, upstream_public, fixture["publicLocal"]["path"],
            )

            public_uri = (work / "public-cache").as_uri()
            bootstrap_cache = work / "bootstrap-cache"
            for uri in (public_uri, bootstrap_cache.as_uri()):
                run(["nix", "copy", "--to", f"{uri}?secret-key={upstream_secret}&compression=none",
                     fixture["publicLocal"]["path"]])
            run(["nix", "copy", "--to", f"{bootstrap_cache.as_uri()}?compression=none", fixture["forgedSigned"]["path"]])
            run(["nix-store", "--delete", fixture["publicLocal"]["path"], fixture["forgedSigned"]["path"]])
            config = f"trusted-public-keys = {upstream_public}\nrequire-sigs = true\nsubstituters =\n"
            with patch.dict(os.environ, {"NIX_CONFIG": config}):
                restore = ["nix", "copy", "--from", bootstrap_cache.as_uri()]
                run([*restore, fixture["publicLocal"]["path"]])
                assert cache.closure_signed(fixture["publicLocal"]["path"])
                rejected = subprocess.run([*restore, fixture["forgedSigned"]["path"]], check=False, capture_output=True)
                assert rejected.returncode != 0 and not valid_paths([fixture["forgedSigned"]["path"]])
                run(["nix", "build", "--no-link", fixture["forgedSigned"]["drv"] + "^*"])
                assert not cache.closure_signed(fixture["forgedSigned"]["path"])
            restored_info = cache.path_info([fixture["publicLocal"]["path"], fixture["forgedSigned"]["path"]])
            assert cache.classify_path_info_signature(
                fixture["publicLocal"]["path"],
                restored_info[fixture["publicLocal"]["path"]],
                cache.parse_trusted_public_keys([upstream_public]),
            ) == ("VALID", "synthetic-public-1")
            assert cache.classify_path_info_signature(
                fixture["forgedSigned"]["path"],
                restored_info[fixture["forgedSigned"]["path"]],
                cache.parse_trusted_public_keys([upstream_public]),
            ) == ("UNTRUSTED", None)
            same_name = upstream_public.split(":")[0] + ":" + public.split(":")[1]
            for keys in ([upstream_public, same_name], [same_name, upstream_public]):
                parsed = cache.parse_trusted_public_keys([*keys, *keys])
                assert len(parsed["synthetic-public-1"]) == 2
                path = fixture["publicLocal"]["path"]
                assert cache.classify_path_info_signature(path, restored_info[path], parsed) == (
                    "VALID", "synthetic-public-1",
                )
            run(["nix-store", "--delete", fixture["publicLocal"]["path"]])

            # Neither a familiar name nor a rotated key should count as trusted provenance.
            rotated_old_secret = signing_key("synthetic-target-0")
            for key_file in (signing_key("cache.nixos.org-1"), rotated_old_secret):
                run(["nix", "store", "sign", "--key-file", str(key_file), fixture["forgedSigned"]["path"]])

            proxy_log = work / "oranc.log"
            with (
                patch.dict(os.environ, {"RUST_LOG": "oranc=info,oranc::registry=debug"}),
                local_registry(work) as (registry_process, registry_port),
                local_oranc(proxy_log) as (_, proxy_port),
            ):
                registry = f"127.0.0.1:{registry_port}"
                proxy = f"http://127.0.0.1:{proxy_port}/{registry}"
                shared_uri = proxy + "/synthetic/shared-core"
                target_uri = proxy + "/synthetic/cache-test"
                read_substituters = [public_uri, shared_uri, target_uri]
                oranc_push(registry, "synthetic/shared-core")
                cfg_client_state = work / "configure-client-state"
                cfg_client_state.mkdir()
                (cfg_client_state / "nix-base.conf").write_text(
                    "experimental-features = nix-command flakes\n"
                    "substituters = https://cache.nixos.org\n"
                    "trusted-public-keys = cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY=\n"
                )
                cache.atomic_json(cfg_client_state / "manifest.json", {"cache": {
                    "targetUri": target_uri, "readSubstituters": read_substituters,
                    "trustedPublicKeys": [upstream_public, shared_public, public],
                }})
                for publish, expected in ((False, [public_uri, shared_uri]), (True, read_substituters)):
                    if publish:
                        oranc_push(registry, "synthetic/cache-test")
                    assert cache.configure_client(cfg_client_state, publish=publish) == expected
                    assert f"substituters = {' '.join(expected)}" in (cfg_client_state / "nix.conf").read_text().splitlines()

                oranc_push(registry, "synthetic/shared-core", path=fixture["sharedOci"]["path"],
                           ORANC_SIGNING_KEY=shared_secret.read_text().strip())
                run(["nix-store", "--delete", fixture["sharedOci"]["path"]])

                with urlopen(target_uri + "/nix-cache-info", timeout=10) as response:
                    assert b"StoreDir: /nix/store" in response.read()

                real_nixos_org_key = "cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY="
                trusted_public_keys = [real_nixos_org_key, upstream_public, shared_public, public]
                publisher_settings = {
                    "public_key": public, "registry": registry, "repository": "synthetic/cache-test",
                    "trusted_public_keys": trusted_public_keys, "no_ssl": True,
                }
                client_nix_config = (
                    os.environ.get("NIX_CONFIG", "")
                    + f"\nsubstituters = {' '.join(read_substituters)}\n"
                    + "extra-substituters =\n"
                    + f"trusted-public-keys = {' '.join(trusted_public_keys)}\n"
                    + "extra-trusted-public-keys =\n"
                    + "require-sigs = true\n"
                    + "fallback = true\n"
                    + "narinfo-cache-negative-ttl = 0\n"
                )

                # 1. Incremental publication during live build + error reporting + checkpoints.
                with (
                    patch.dict(os.environ, {"NIX_CONFIG": client_nix_config}),
                    publishing(state, inventory, secret=secret, **publisher_settings) as publisher,
                ):
                    run_build([entry("large")], state=state, phase="preparation")
                    annotations = io.StringIO()
                    with ThreadPoolExecutor(max_workers=1) as pool, redirect_stderr(annotations):
                        future = pool.submit(
                            run_build,
                            [*dependencies, entry("failure")],
                            state=state,
                            phase="dependencies",
                            jobs=2,
                            github_actions=True,
                        )
                        try:
                            assert entered.wait(180), "the dependent build did not reach its gate"
                            deadline = time.monotonic() + 120
                            receipt = state / "published-paths.json"
                            expected_live = {
                                fixture["large"]["path"],
                                fixture["child"]["path"],
                            }
                            while not receipt.exists() or not expected_live.issubset(
                                json.loads(receipt.read_text())
                            ):
                                status = json.loads((state / "cache/status.json").read_text())
                                assert status["result"] == "running", status
                                if time.monotonic() >= deadline:
                                    checks.expect(False, "order", "No live publication of completed dependencies")
                                    break
                                time.sleep(0.2)
                            else:
                                verify(target_uri, sorted(expected_live), public)
                            while not (
                                errors := [
                                    event
                                    for event in read_records(state / "timings.jsonl")
                                    if event["kind"] == "build-error"
                                ]
                            ):
                                assert time.monotonic() < deadline, (
                                    "build failure was not reported while the peer was running"
                                )
                                time.sleep(0.1)
                            assert errors[0]["phase"] == "dependencies"
                            while True:
                                retained = (state / errors[0]["log"]).read_text()
                                if (
                                    "synthetic builder stdout" in retained
                                    and "synthetic builder stderr" in retained
                                ):
                                    break
                                assert time.monotonic() < deadline
                                time.sleep(0.1)
                            while "::error::" not in annotations.getvalue():
                                if time.monotonic() >= deadline:
                                    checks.expect(False, "annotation")
                                    break
                                time.sleep(0.1)
                            assert not future.done()
                        finally:
                            release.set()

                        try:
                            future.result()
                        except RuntimeError:
                            assert valid_paths(
                                [fixture[name]["path"] for name in dependency_names]
                            ) == {fixture[name]["path"] for name in dependency_names}
                        else:
                            raise AssertionError("synthetic failing build unexpectedly succeeded")

                    attempt = [
                        e for e in read_records(state / "timings.jsonl") if e.get("attempt") == errors[0]["attempt"]
                    ]
                    assert [e for e in attempt if e["kind"] == "build-error"] == [errors[0]]
                    checks.expect(annotations.getvalue().count("::error::") == 1, "annotation")
                    assert "independent builds continue" in errors[0]["message"]
                    failed_batch = next(e for e in attempt if e["kind"] == "build")
                    assert "synthetic builder stderr" in failed_batch["diagnostic"]
                    checks.expect(
                        failed_batch["afterErrorSeconds"] == failed_batch["seconds"] - errors[0]["seconds"], "metrics"
                    )
                    head = render(state).split("### Cache publication")[0]
                    assert "synthetic builder stderr" in head and failed_batch["log"] in head
                    assert valid_paths([fixture["root"]["path"]]) == set()
                    publisher.checkpoint("dependencies")
                    first = set(json.loads(receipt.read_text()))
                    # child, large, largePeer, driver, and forgedSigned (forged cache.nixos.org-1 +
                    # rotated-out key) are published, while publicLocal and sharedOci were substituted
                    # with trusted upstream signatures and skipped as upstreamHits.
                    expected_first = {
                        fixture[name]["path"]
                        for name in ("child", "large", "largePeer", "driver", "forgedSigned")
                    }
                    assert first == expected_first, {"actual": first, "expected": expected_first}
                    first_uploads = [
                        event
                        for event in read_records(state / "timings.jsonl")
                        if event["kind"] == "cache-upload" and event["returncode"] == 0
                    ]
                    checks.expect(sum(event["paths"] for event in first_uploads) == len(first), "metrics", first_uploads)
                    verify(target_uri, first, public)

                    # Build root VM fixture & verify classification labels.
                    run_build([test], state=state, phase="vm-fixture")
                    # Re-run clean dependencies attempt so all required groups succeeded before verify_results:
                    run_build(dependencies, state=state, phase="dependencies")
                    report.verify_results(state, "candidate")
                    assert "synthetic builder stderr" not in render(state)
                    driver_attempts = [
                        e for e in read_records(state / "timings.jsonl")
                        if e["kind"] == "target" and e["name"] == "driver"
                    ]
                    assert driver_attempts[0]["source"] == "executed" and driver_attempts[1]["source"] == "local reuse"
                    assert driver_attempts[0]["buildSeconds"] == driver_attempts[1]["buildSeconds"] > 0

                    candidate_vm = [
                        event
                        for event in read_records(state / "timings.jsonl")
                        if event.get("vm")
                    ][-1]
                    assert candidate_vm["source"] == "executed" and candidate_vm["success"]
                    checks.expect(candidate_vm["buildSeconds"] is not None and candidate_vm["buildSeconds"] >= 0, "metrics")

                    # Failed retry must supersede earlier success and collect VM failure evidence with 0755/0644 modes.
                    failed = entry("failure", vm=True) | {"name": test["name"]}
                    try:
                        run_build([failed], state=state, phase="vm-fixture")
                    except RuntimeError:
                        pass
                    else:
                        raise AssertionError("the retry should fail")
                    events = read_records(state / "timings.jsonl")
                    failed_attempt = [event for event in events if event["kind"] == "build"][-1]
                    assert failed_attempt["returncode"] != 0
                    failed_evidence = next(
                        event
                        for event in events
                        if event["kind"] == "vm-evidence" and event["attempt"] == failed_attempt["attempt"]
                    )
                    retained = state / failed_evidence["path"] / Path(failed["outputs"][0]).name
                    assert json.loads((retained / "artifacts/network.json").read_text()) == {
                        "fixture": "failed application network log"
                    }
                    assert (retained / "artifacts").stat().st_mode & 0o777 == 0o755
                    assert (retained / "artifacts/network.json").stat().st_mode & 0o777 == 0o644
                    try:
                        report.verify_results(state, "candidate")
                    except RuntimeError:
                        pass
                    else:
                        raise AssertionError("previous success hid latest failed retry")

                    run_build([test], state=state, phase="vm-fixture")
                    report.verify_results(state, "candidate")

                    publisher.checkpoint("results", finish=True)
                    published_incremental = set(json.loads(receipt.read_text()))
                    assert published_incremental - first == {
                        fixture[name]["path"] for name in ("root", "runtimeInput", "referencedLocal")
                    }
                    assert fixture["localOnly"]["path"] not in published_incremental
                    verify(target_uri, [fixture["root"]["path"]], public)

                    assert publication_paths(state, "selection", "excluded") == {
                        fixture[name]["path"] for name in ("source", "restricted", "bundle")
                    }
                    upstream_paths = {fixture[name]["path"] for name in ("publicLocal", "sharedOci")}
                    assert publication_paths(state, "upload", "upstreamHits") == upstream_paths

                # Excluded wrappers must stop traversal before their payload.
                wrapper_paths = [fixture["excludedWrapper"]["path"]]
                wrapper_publisher = fixture_publisher(work / "wrapper-exclusion", publisher_settings, secret,
                                                      wrapper_paths, excluded=wrapper_paths)
                wrapper_publisher.discover(wrapper_paths)
                assert fixture["innerPayload"]["path"] not in wrapper_publisher.seen
                assert not wrapper_publisher.pending

                # Substitution replaces both upstream and previously published paths.
                target_paths = expected_first | {fixture[name]["path"] for name in ("root", "runtimeInput", "referencedLocal")}
                run(["nix-store", "--delete", *sorted(target_paths | upstream_paths)])
                with patch.dict(os.environ, {"NIX_CONFIG": client_nix_config}):
                    drvs = [fixture[name]["drv"] + "^*" for name in ("root", "driver", "endPhaseItem")]
                    run(["nix", "build", "--no-link", *drvs])

                eop_state = work / "post-substitute"
                eop_manifest = {
                    "roots": [fixture[name]["drv"] for name in ("root", "localOnly", "endPhaseItem")],
                    "cache": manifest["cache"] | {
                        "registry": registry, "repository": "synthetic/cache-test", "publicKey": public,
                        "mode": "incremental", "targetUri": target_uri,
                        "readSubstituters": read_substituters, "trustedPublicKeys": trusted_public_keys,
                    },
                }
                eop_cfg = cache.build_publisher_configuration(eop_manifest, no_ssl=True)
                eop_cfg["inventory"]["outputs"] = [
                    path for path in eop_cfg["inventory"]["outputs"] if f"-{work.name}-" in path
                ]
                with publishing(eop_state, eop_cfg["inventory"], secret=secret, **publisher_settings) as publisher:
                    publisher.checkpoint("post-substitute", finish=True)
                eop_published = json.loads((eop_state / "published-paths.json").read_text())
                assert publication_paths(eop_state, "upload", "upstreamHits") == upstream_paths
                assert publication_paths(eop_state, "upload", "targetHits") == target_paths
                fresh = fixture["endPhaseItem"]["path"]
                assert fresh in eop_published and set(eop_published) <= target_paths | {fresh}
                checks.expect(eop_published == [fresh], "reuse", eop_published)

                # Restore all three caches through the client configuration installed by nix-cache.sh.
                restore_paths = sorted(upstream_paths | target_paths | {fresh})
                expected_bytes = {path: Path(path).read_bytes() for path in restore_paths}
                run(["nix-store", "--delete", *restore_paths])

                def mk_test_cache_config_expr(*, cache_lib_path="./infra/nix/cache.nix", addr_attr="listenAddress", private=False):
                    private_target = f"""
                      privateTarget = {{
                        registry = "127.0.0.1:{registry_port}";
                        repository = "synthetic/private";
                        publicKey = {json.dumps(public)};
                      }};
                    """ if private else ""
                    return f"""
                    (import {cache_lib_path}).mkCacheConfig {{
                      target = {{
                        registry = "127.0.0.1:{registry_port}";
                        repository = "synthetic/cache-test";
                        publicKey = {json.dumps(public)};
                      }};
                      {private_target}
                      extraRepositories = [
                        {{
                          registry = "127.0.0.1:{registry_port}";
                          repository = "synthetic/shared-core";
                          publicKey = {json.dumps(shared_public)};
                        }}
                      ];
                      {addr_attr} = "127.0.0.1";
                      port = {proxy_port};
                      publicDefaults = {{
                        substituters = [ {json.dumps(public_uri)} ];
                        trusted-public-keys = [ {json.dumps(upstream_public)} ];
                      }};
                    }}
                    """

                client = work / "client"
                (client / "nix").mkdir(parents=True)
                shutil.copytree(ROOT / "infra/nix", client / "infra/nix")
                shutil.copytree(ROOT / "infra/scripts", client / "infra/scripts")
                custom_cache_nix = client / "nix/cache-config.nix"
                custom_cache_nix.write_text(
                    mk_test_cache_config_expr(cache_lib_path="../infra/nix/cache.nix")
                )
                (client / "flake.nix").write_text(
                    "{\n"
                    "  outputs = inputs@{ self }: {\n"
                    "    lib.ci = (import ./infra/nix/ci.nix {}).mkProject {\n"
                    "      flake = self;\n"
                    "      inherit inputs;\n"
                    "      lockFile = null;\n"
                    f"      cacheConfig = ({mk_test_cache_config_expr()});\n"
                    "      scopes.default.build = {};\n"
                    "      update.lanes = [];\n"
                    "    };\n"
                    "  };\n"
                    "}\n"
                )
                config_home = work / "config"
                nix_conf = config_home / "nix/nix.conf"
                nix_conf.parent.mkdir(parents=True)
                nix_conf.write_text("# Existing client settings\nconnect-timeout = 7\nsandbox-fallback = true\n")
                with patch.dict(
                    os.environ,
                    {
                        "XDG_CACHE_HOME": str(work / "restored-client-cache"),
                        "XDG_CONFIG_HOME": str(config_home),
                        "NIX_USER_CONF_FILES": str(nix_conf),
                    },
                ):
                    run([
                        "bash",
                        str(ROOT / "infra/scripts/nix-cache.sh"),
                        "install",
                        "--project-dir",
                        str(client),
                        "--fragment-name",
                        "nixos-config-cache.conf",
                    ])
                    run([
                        "bash",
                        str(ROOT / "infra/scripts/nix-cache.sh"),
                        "install",
                        "--config-file",
                        str(custom_cache_nix),
                        "--fragment-name",
                        "nixos-config-cache.conf",
                    ])
                    lines = nix_conf.read_text().splitlines()
                    assert "# Existing client settings" in lines
                    assert lines.count("include nixos-config-cache.conf") == 1
                    settings = json.loads(run(["nix", "config", "show", "--json"]))
                    assert settings["connect-timeout"]["value"] == 7
                    assert target_uri in settings["substituters"]["value"]
                    assert shared_uri in settings["substituters"]["value"]
                    assert public_uri in settings["substituters"]["value"]
                    assert settings["require-sigs"]["value"]

                    run_build(
                        [test, entry("driver"), entry("endPhaseItem")],
                        state=state,
                        phase="vm-fixture",
                        pass_name="restored",
                    )

                restored_vm = [
                    event for event in read_records(state / "timings.jsonl") if event.get("vm")
                ][-1]
                assert restored_vm["source"] == "cache restored" and restored_vm["success"]
                checks.expect(
                    restored_vm["buildSeconds"] is None
                    and restored_vm["restoreSeconds"] is not None
                    and restored_vm["restoreSeconds"] >= 0,
                    "metrics",
                )
                assert all(Path(path).read_bytes() == content for path, content in expected_bytes.items())

                zero_dup_state = work / "post-restore-zero-upload"
                zero_dup_state.mkdir()
                with publishing(zero_dup_state, eop_cfg["inventory"], secret=secret, **publisher_settings) as publisher:
                    publisher.checkpoint("post-restore", finish=True)
                duplicate_receipt = zero_dup_state / "published-paths.json"
                if duplicate_receipt.exists():
                    assert set(json.loads(duplicate_receipt.read_text())) <= target_paths | {fresh}
                    checks.expect(False, "reuse")

                # 4b. Background priority uploads larger regular artifacts ahead of smaller ones,
                #     and `prepares` skips driver realization when its downstream target is cached.
                run([
                    "nix",
                    "build",
                    "--no-link",
                    fixture["mediumRegular"]["drv"] + "^out",
                    fixture["tinyRegular"]["drv"] + "^out",
                ])
                priority_state = work / "background-priority"
                with patch.object(cache, "BACKGROUND_BATCH", 1):
                    priority_pub = fixture_publisher(
                        priority_state, publisher_settings, secret,
                        [fixture["mediumRegular"]["path"], fixture["tinyRegular"]["path"]],
                    )
                    priority_pub.reconcile()
                    priority_pub.upload(drain=False)
                    assert len(priority_pub.published) == len(priority_pub.pending) == 1
                    assert priority_pub.published | set(priority_pub.pending) == priority_pub.outputs
                    checks.expect(priority_pub.published == {fixture["mediumRegular"]["path"]}, "order")
                    checks.expect(set(priority_pub.pending) == {fixture["tinyRegular"]["path"]}, "order")

                nixpkgs_out = (
                    run(
                        [
                            "nix",
                            "eval",
                            "--no-update-lock-file",
                            "--impure",
                            "--raw",
                            "--expr",
                            f'(builtins.getFlake ("git+file://" + toString ./. )).inputs.{args.nixpkgs_input}.outPath',
                        ],
                        cwd=ROOT,
                    )
                    .decode()
                    .strip()
                )

                def init_ci_flake(target_dir, flake_body):
                    target_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(ROOT / "infra/nix", target_dir / "infra/nix", dirs_exist_ok=True)
                    shutil.copytree(ROOT / "infra/scripts", target_dir / "infra/scripts", dirs_exist_ok=True)
                    (target_dir / "flake.nix").write_text(flake_body, encoding="utf-8")
                    run(["nix", "flake", "lock"], cwd=target_dir)

                run(["nix-store", "--delete", fixture["root"]["path"], fixture["driver"]["path"]])
                prepares_project = work / "prepares-project"
                prepares_project.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(common_defs_nix, prepares_project / "common-defs.nix")
                for filename in ("upgrade.nix", "upgrade.py"):
                    shutil.copyfile(ROOT / "tests" / filename, prepares_project / filename)
                init_ci_flake(
                    prepares_project,
                    f"""
                    {{
                      inputs.nixpkgs.url = {json.dumps("path:" + nixpkgs_out)};
                      outputs = inputs@{{ self, nixpkgs }}:
                        let
                          pkgs = nixpkgs.legacyPackages.x86_64-linux;
                          ciLib = import ./infra/nix/ci.nix {{}};
                          defs = import ./common-defs.nix {{ inherit pkgs; }};
                          inherit (defs) prefix mkItem child publicLocal sharedOci source restricted bundle driver root;
                          deltaBundle = pkgs.runCommand "${{prefix}}-delta-bundle" {{}} ''
                            printf '%s' "delta-bundle-refs:${{restricted}}:${{publicLocal}}" > $out
                          '';
                          cachedVm = root // {{ inherit driver; }};
                          uncachedDriver = pkgs.runCommand "${{prefix}}-uncached-driver" {{}} ''
                            printf '%s' "driver-refs:${{publicLocal}}:${{sharedOci}}:${{child}}:${{deltaBundle}}:${{restricted}}" > $out
                          '';
                          uncachedVm = import ./upgrade.nix {{
                            inherit pkgs;
                            job = "uncached-vm";
                            warnings.fixture = "Fixture warning";
                          }} (mode: pkgs.runCommand "${{prefix}}-uncached-vm-suite" {{
                            requiredSystemFeatures = [ "kvm" "nixos-test" ];
                            passthru.driver = uncachedDriver;
                          }} ''
                            grep -q "driver-refs:" ${{uncachedDriver}}
                            test -s ${{deltaBundle}}
                            mkdir -p "$out"
                            printf 'uncached-vm-pass' > "$out/verdict"
                            ${{pkgs.python3}}/bin/python3 - "$out" <<'PY'
                            import runpy, sys
                            checks = runpy.run_path("${{mode.module}}")["checks"]
                            checks.write(sys.argv[1])
                            PY
                          '');
                          untrustedDriver = pkgs.runCommand "${{prefix}}-untrusted-driver" {{}} ''
                            printf 'untrusted-driver-ready' > $out
                          '';
                          untrustedVm = (pkgs.runCommand "${{prefix}}-untrusted-vm-suite" {{}} ''
                            test "$(cat ${{untrustedDriver}})" = 'untrusted-driver-ready'
                            printf 'untrusted-vm-pass' > $out
                          '') // {{ driver = untrustedDriver; }};
                          privateRuntime = pkgs.writeText "${{prefix}}-private-runtime" "bundle runtime";
                          privateArtifact = mkItem "private-artifact" "private bundle";
                          exportArtifact = pkgs.runCommand "${{prefix}}-export-oci" {{}} ''
                            printf '%s' "unsigned-oci-bundle-payload:${{restricted}}:${{sharedOci}}:${{child}}:${{privateRuntime}}" > $out
                          '';
                          exportCli = mkItem "export-cli" "redistributable-publish-cli:${{child}}";
                          cacheConfig = {mk_test_cache_config_expr(addr_attr="ciListenAddress", private=True)};
                        in {{
                          lib.ci = ciLib.mkProject {{
                            flake = self;
                            inherit inputs cacheConfig;
                            scopes.default = {{
                              buildName = "dependencies";
                              build = {{
                                inherit child privateArtifact;
                                export-oci = exportArtifact;
                                export-cli = exportCli;
                              }};
                              exportJobs = [ "export-oci" "export-cli" ];
                              vmGroups = [
                                {{ name = "vm-cached"; checks.cached-vm = cachedVm; }}
                                {{ name = "vm-untrusted"; checks.untrusted-vm = untrustedVm; }}
                                {{ name = "vm-uncached"; checks.uncached-vm = uncachedVm; }}
                              ];
                              cachePolicy = {{
                                excludedPaths = [ (toString source) (toString restricted) (toString privateArtifact) ];
                                excludedDerivations = [ restricted.drvPath ];
                                bundles = [ bundle.drvPath deltaBundle.drvPath exportArtifact.drvPath privateArtifact.drvPath ];
                                privateBuilds = [
                                  {{
                                    name = "restricted";
                                    drv = restricted.drvPath;
                                    outputs = [ (toString restricted) ];
                                  }}
                                ];
                              }};
                            }};
                            update = {{
                              lanes = [];
                              manualInputs = [ "nixpkgs" ];
                            }};
                          }};
                        }};
                    }}
                    """,
                )
                prepares_state = work / "prepares-state"
                prepares_manifest = evaluate.evaluate_manifest(
                    project_dir=prepares_project,
                    state=prepares_state,
                )
                assert not (prepares_project / ".git").exists()
                assert prepares_manifest["flakeRef"].startswith("path:")
                assert prepares_manifest["scope"] == "default"
                private_uri = f"http://127.0.0.1:{proxy_port}/127.0.0.1:{registry_port}/synthetic/private"
                assert prepares_manifest["cache"]["private"] == {
                    "registry": publisher_settings["registry"], "repository": "synthetic/private",
                    "publicKey": public, "targetUri": private_uri,
                }
                assert cache.configure_client(prepares_state) == read_substituters
                oranc_push(registry, "synthetic/private")
                assert cache.configure_client(prepares_state, publish=True) == [*read_substituters, private_uri]
                assert prepares_manifest["exportJobs"] == ["export-oci", "export-cli"]
                export_targets_by_name = {
                    item["name"]: item for item in prepares_manifest["exportTargets"]
                }
                export_oci_drv = export_targets_by_name["export-oci"]["drv"]
                export_oci_path = export_targets_by_name["export-oci"]["outputs"][0]
                export_cli_drv = export_targets_by_name["export-cli"]["drv"]
                export_cli_path = export_targets_by_name["export-cli"]["outputs"][0]
                uncached_driver_entry = next(
                    e
                    for g in prepares_manifest["groups"]
                    if g["name"] == "dependencies"
                    for e in g["entries"]
                    if e["name"] == "uncached-vm-driver"
                )
                uncached_driver_drv = uncached_driver_entry["drv"]
                uncached_driver_path = uncached_driver_entry["outputs"][0]
                uncached_vm_entry = next(
                    e
                    for g in prepares_manifest["groups"]
                    if g["name"] == "vm-uncached"
                    for e in g["entries"]
                    if e["name"] == "uncached-vm"
                )
                uncached_vm_drv = uncached_vm_entry["drv"]
                raw_vm = uncached_vm_entry["rawCheck"]
                assert uncached_driver_entry["prepares"]["rawCheck"] == raw_vm
                assert raw_vm["drv"] == evaluate.eval_flake_json(
                    prepares_project, "lib.ci.scopes.default.jobs.uncached-vm.upgrade.drvPath",
                )
                uncached_vm_path = raw_vm["outputs"][0]
                gate_output, = uncached_vm_entry["outputs"]
                untrusted_driver_entry = next(
                    e
                    for g in prepares_manifest["groups"]
                    if g["name"] == "dependencies"
                    for e in g["entries"]
                    if e["name"] == "untrusted-vm-driver"
                )
                untrusted_driver_drv = untrusted_driver_entry["drv"]
                untrusted_driver_path = untrusted_driver_entry["outputs"][0]
                untrusted_vm_entry = next(
                    e
                    for g in prepares_manifest["groups"]
                    if g["name"] == "vm-untrusted"
                    for e in g["entries"]
                    if e["name"] == "untrusted-vm"
                )
                untrusted_vm_drv = untrusted_vm_entry["drv"]
                untrusted_vm_path = untrusted_vm_entry["outputs"][0]
                delta_bundle_drv = next(
                    b
                    for b in prepares_manifest["cache"]["bundles"]
                    if b.endswith("-delta-bundle.drv")
                )
                delta_bundle_node = next(
                    iter(
                        json.loads(run(["nix", "derivation", "show", delta_bundle_drv]))[
                            "derivations"
                        ].values()
                    )
                )
                delta_bundle_path = "/nix/store/" + delta_bundle_node["outputs"]["out"]["path"]

                def evict_synthetic_store_paths(targets):
                    existing_targets = sorted(valid_paths(targets))
                    if not existing_targets:
                        return
                    referrers = (
                        run(["nix-store", "--query", "--referrers-closure", *existing_targets])
                        .decode()
                        .splitlines()
                    )
                    evict_closure = sorted({
                        p for p in (*existing_targets, *referrers) if f"-{work.name}-" in p
                    })
                    if evict_closure:
                        run(["nix-store", "--delete", *evict_closure])

                # A narinfo signed only by the retired key must trigger driver recovery.
                run(["nix", "build", "--no-link", untrusted_vm_entry["drv"] + "^*"])
                oranc_push(registry, "synthetic/cache-test", path=untrusted_vm_path,
                           ORANC_SIGNING_KEY=rotated_old_secret.read_text().strip())
                run(["nix-store", "--delete", untrusted_vm_path, untrusted_driver_path])

                # 4c. Multi-runner Stage 1 (`run-groups --mode non-vm` + live publisher) + `plan-vms` +
                #     .drv-less Stage 2 (`nix-ci instantiate --group` + scoped `Publisher`) +
                #     .drv-less Stage 3 (`nix-ci prepare-exports` direct substitution vs targeted build) +
                #     `report merge-timings` + `report verify`.
                stage1_state = work / "multi-runner-stage1"
                stage1_manifest = evaluate.evaluate_manifest(
                    project_dir=prepares_project,
                    state=stage1_state,
                )
                stage1_cfg = cache.build_publisher_configuration(stage1_manifest, no_ssl=True)
                assert export_cli_path in stage1_cfg["inventory"]["outputs"]
                assert {
                    export_oci_path,
                    delta_bundle_path,
                    fixture["restricted"]["path"],
                    fixture["source"]["path"],
                } <= set(stage1_cfg["inventory"]["excluded"])
                stage1_inv = fixture_inventory(stage1_cfg["inventory"])
                plan_out = work / "plan-github-output"
                plan_json = work / "vm-plan.json"
                plan = build.plan_vms

                def plan_with_fallback(**kwargs):
                    assert (stage1_state / "cache/post-build-hook").exists()
                    assert valid_paths([fixture["driver"]["path"], untrusted_driver_path]) == set()
                    return plan(**kwargs)

                with patch.dict(os.environ, {"NIX_CONFIG": client_nix_config}):
                    with (
                        patch.dict(os.environ, {"GITHUB_OUTPUT": str(plan_out)}),
                        patch.object(cache, "build_publisher_configuration", return_value=stage1_cfg | {"inventory": stage1_inv}),
                        patch.object(build, "plan_vms", plan_with_fallback),
                    ):
                        vm_plan = build.run_all_groups(
                            state=stage1_state, mode="non-vm", publish=True, plan_vms_path=plan_json,
                            signing_key_file=one_time_key(stage1_state, secret),
                        )
                    assert not (stage1_state / "cache/post-build-hook").exists()
                    assert valid_paths([uncached_driver_path, export_oci_path, export_cli_path]) == {
                        uncached_driver_path,
                        export_oci_path,
                        export_cli_path,
                    }
                    assert (stage1_state / "jobs/export-oci").resolve() == Path(export_oci_path).resolve()
                    assert (stage1_state / "jobs/export-cli").resolve() == Path(export_cli_path).resolve()
                    assert valid_paths([uncached_vm_path, untrusted_vm_path]) == set()

                    # Redistributable export-cli and child are in target_uri; excluded bundles/restricted are NOT!
                    verify(target_uri, [export_cli_path, fixture["child"]["path"], untrusted_driver_path], public)
                    assert untrusted_driver_path in json.loads((stage1_state / "published-paths.json").read_text())
                    private_runtime, = [
                        p for p in cache.path_info([export_oci_path])[export_oci_path]["references"]
                        if p.endswith("-private-runtime")
                    ]
                    private_only = {
                        export_oci_path, delta_bundle_path, fixture["restricted"]["path"],
                        fixture["bundle"]["path"], private_runtime, str((stage1_state / "jobs/privateArtifact").resolve()),
                    }
                    private_published = set(json.loads((stage1_state / "private-published-paths.json").read_text()))
                    assert private_published == private_only | {fixture["child"]["path"]}, private_published
                    verify(private_uri, sorted(private_published), public)
                    assert_absent_from_cache(private_uri, [
                        fixture[name]["path"] for name in ("publicLocal", "sharedOci", "source")
                    ], public)
                    assert "publish-dependencies (private)" in render(stage1_state)
                    assert_absent_from_cache(
                        target_uri,
                        [*private_only, fixture["source"]["path"]],
                        public,
                    )

                    assert vm_plan == {
                        "uncachedGroups": ["vm-untrusted", "vm-uncached"],
                        "cachedGroups": ["vm-cached"],
                    }, vm_plan
                    assert valid_paths([fixture["root"]["path"], untrusted_driver_path]) == {
                        fixture["root"]["path"],
                        untrusted_driver_path,
                    }
                    assert valid_paths([untrusted_vm_path]) == set()
                    assert (stage1_state / "jobs/cached-vm").resolve() == Path(
                        fixture["root"]["path"]
                    ).resolve()
                    assert json.loads(plan_json.read_text()) == vm_plan
                    plan_kv = dict(line.split("=", 1) for line in plan_out.read_text().splitlines())
                    assert json.loads(plan_kv["vm-groups"]) == ["vm-untrusted", "vm-uncached"]
                    assert plan_kv["has-vms"] == "true"

                    # Each runner starts with a manifest and no local results or derivations.
                    export_inputs = [
                        export_oci_drv, export_oci_path, export_cli_drv, export_cli_path,
                        delta_bundle_drv, delta_bundle_path, fixture["sharedOci"]["path"],
                        fixture["restricted"]["drv"], fixture["restricted"]["path"],
                        fixture["child"]["drv"], fixture["child"]["path"],
                    ]
                    stage2_inputs = [
                        *export_inputs, uncached_vm_drv, raw_vm["drv"], uncached_vm_path,
                        uncached_driver_drv, uncached_driver_path, untrusted_vm_drv, untrusted_vm_path,
                        untrusted_driver_drv, untrusted_driver_path, fixture["sharedOci"]["drv"],
                        fixture["publicLocal"]["drv"], fixture["publicLocal"]["path"],
                    ]
                    evict_synthetic_store_paths(stage2_inputs)
                    assert not valid_paths(stage2_inputs)
                    with expect_error(subprocess.CalledProcessError):
                        cache.build_publisher_configuration(stage1_manifest, group_name="vm-uncached", no_ssl=True)

                    def runner_state(name):
                        directory = work / name
                        directory.mkdir()
                        shutil.copyfile(stage1_state / "manifest.json", directory / "manifest.json")
                        return directory

                    def run_ci(directory, operation, *options):
                        run([sys.executable, "-B", str(ROOT / "infra/ci"), operation, "--state", str(directory), *options])

                    stage2_state = runner_state("multi-runner-stage2-vm-uncached")
                    run_ci(stage2_state, "instantiate", "--project-dir", str(prepares_project), "--group", "vm-uncached")
                    assert valid_paths([uncached_vm_drv]) == {uncached_vm_drv}
                    assert valid_paths([untrusted_vm_drv, export_oci_drv, export_cli_drv]) == set()

                    stage2_cfg = cache.build_publisher_configuration(
                        report.load_manifest(stage2_state),
                        group_name="vm-uncached",
                        no_ssl=True,
                    )
                    assert uncached_vm_path in stage2_cfg["inventory"]["outputs"]
                    assert Path(raw_vm["drv"]).name in stage2_cfg["inventory"]["derivations"]
                    assert gate_output not in stage2_cfg["inventory"]["outputs"]
                    assert set(stage2_cfg["inventory"]["private"]["outputs"]) == {
                        delta_bundle_path, fixture["restricted"]["path"],
                    }
                    assert {
                        delta_bundle_path,
                        fixture["restricted"]["path"],
                    } <= set(stage2_cfg["inventory"]["excluded"])
                    stage2_inv = fixture_inventory(stage2_cfg["inventory"])
                    with (
                        patch.dict(os.environ, {"NIX_CONFIG": client_nix_config + f"extra-substituters = {private_uri}\n"}),
                        patch.object(
                            cache, "build_publisher_configuration", return_value=stage2_cfg | {"inventory": stage2_inv},
                        ) as configure,
                    ):
                        build.build_group(
                            state=stage2_state, group_name="vm-uncached", publish=True,
                            signing_key_file=one_time_key(stage2_state, secret),
                        )
                        assert configure.call_args.kwargs["group_name"] == "vm-uncached"
                    assert not (stage2_state / "cache/post-build-hook").exists()
                    assert any(
                        event["kind"] == "cache-checkpoint" and event["phase"] == "publish-vm-uncached"
                        and event["returncode"] == 0 for event in read_records(stage2_state / "timings.jsonl")
                    )

                    assert cache.closure_signed(delta_bundle_path)
                    assert not (stage2_state / "private-published-paths.json").exists()
                    assert (Path(gate_output) / "verdict").read_text() == "uncached-vm-pass"
                    verify(target_uri, [uncached_vm_path], public)
                    evict_synthetic_store_paths([gate_output, uncached_vm_path])
                    assert not valid_paths([gate_output, uncached_vm_path])
                    reuse_state = work / "strict-reuse"
                    reuse_state.mkdir()
                    (reuse_state / "manifest.json").write_text(json.dumps({
                        "groups": [g for g in stage1_manifest["groups"] if g["name"] == "vm-uncached"],
                    }))
                    with patch.dict(os.environ, {"NIX_CONFIG": client_nix_config}):
                        assert not build.resolve_prepared_entries([uncached_driver_entry])[0]
                        assert build.plan_vms(state=reuse_state)["cachedGroups"] == ["vm-uncached"]
                        evict_synthetic_store_paths([gate_output, uncached_vm_path])
                        build.build_group(state=reuse_state, group_name="vm-uncached")
                    reused = [e for e in read_records(reuse_state / "timings.jsonl") if e["kind"] == "target"]
                    assert [e["source"] for e in reused] == ["cache restored", "cache restored"]
                    report.verify_results(reuse_state)
                    assert (Path(gate_output) / "verdict").read_text() == "uncached-vm-pass"
                    assert_absent_from_cache(
                        target_uri,
                        [delta_bundle_path, fixture["restricted"]["path"], export_oci_path],
                        public,
                    )

                    # Omitting --project-dir exercises the manifest fallback.
                    stage2_untrusted = runner_state("multi-runner-stage2-vm-untrusted")
                    assert valid_paths([untrusted_vm_drv]) == set()
                    run_ci(stage2_untrusted, "instantiate", "--group", "vm-untrusted")
                    assert valid_paths([untrusted_vm_drv]) == {untrusted_vm_drv}
                    assert valid_paths([export_oci_drv, export_cli_drv]) == set()
                    build.build_group(state=stage2_untrusted, group_name="vm-untrusted")
                    assert Path(untrusted_vm_path).read_text() == "untrusted-vm-pass"

                    # Verify `nix-ci instantiate --group private` re-instantiates deleted privateBuilds .drv files.
                    evict_synthetic_store_paths([fixture["restricted"]["drv"]])
                    assert valid_paths([fixture["restricted"]["drv"]]) == set()
                    run_ci(stage2_state, "instantiate", "--group", "private")
                    assert valid_paths([fixture["restricted"]["drv"]]) == {fixture["restricted"]["drv"]}

                    evict_synthetic_store_paths(export_inputs)
                    assert not valid_paths(export_inputs)
                    stage3_state = runner_state("stage3-finalize-state")
                    run_ci(stage3_state, "prepare-exports", "--project-dir", str(prepares_project))
                    assert valid_paths([export_oci_path, export_cli_path]) == {export_oci_path, export_cli_path}

                    def assert_export_links(directory):
                        assert (directory / "jobs/export-oci").resolve() == Path(export_oci_path).resolve()
                        assert (directory / "jobs/export-cli").resolve() == Path(export_cli_path).resolve()

                    assert_export_links(stage3_state)
                    # The cached CLI comes from substitution. Only the excluded OCI export needs instantiation.
                    assert valid_paths([export_cli_drv]) == set()
                    assert valid_paths([export_oci_drv]) == {export_oci_drv}

                    run_ci(stage3_state, "instantiate", "--exports")
                    assert valid_paths([export_oci_drv, export_cli_drv]) == {export_oci_drv, export_cli_drv}

                    # Minimal manifest containing only `exportTargets` still links `<state>/jobs/<name>`.
                    minimal_export_state = work / "minimal-export-links"
                    cache.atomic_json(minimal_export_state / "manifest.json", {
                        "groups": [], "exportTargets": stage1_manifest["exportTargets"],
                    })
                    build.link_job_outputs(minimal_export_state)
                    assert_export_links(minimal_export_state)

                    with expect_error(RuntimeError, "uncached-vm", "untrusted-vm"):
                        report.verify_results(stage1_state)

                    added_first = report.merge_timings(
                        stage1_state,
                        [stage2_untrusted / "timings.jsonl", stage2_state / "timings.jsonl"],
                    )
                    assert added_first > 0
                    added_duplicate = report.merge_timings(stage1_state, [stage2_untrusted, stage2_state])
                    assert added_duplicate == 0, "merge_timings must deduplicate identical lines"
                    # Now ALL THREE VM groups (vm-cached from plan-vms + vm-untrusted & vm-uncached from Stage 2) pass!
                    report.verify_results(stage1_state)

                # Verify `nix-ci verify --skip-vms` (and `/dev/kvm` guard when not skipping VMs on KVM-less hosts).
                if not evaluate.kvm_available():
                    with tempfile.TemporaryDirectory(prefix="kvm-guard-") as kvm_guard_state:
                        try:
                            evaluate.verify_project(
                                project_dir=prepares_project,
                                state=Path(kvm_guard_state),
                                skip_vms=False,
                            )
                        except RuntimeError as err:
                            assert "/dev/kvm" in str(err), err
                        else:
                            raise AssertionError("verify_project ran VM groups without /dev/kvm")
                prep_lock_before = (prepares_project / "flake.lock").read_bytes()
                verify_state = work / "local-verify-state"
                with patch.dict(os.environ, {"NIX_CONFIG": client_nix_config}):
                    evaluate.verify_project(
                        project_dir=prepares_project,
                        state=verify_state,
                        override_inputs=[("nixpkgs", f"path:{nixpkgs_out}")],
                        skip_vms=True,
                        jobs=2,
                    )
                assert (prepares_project / "flake.lock").read_bytes() == prep_lock_before
                assert (verify_state / "jobs/export-oci").exists()
                assert (verify_state / "jobs/export-cli").exists()

                # 5. Authenticated recovery & interrupted NAR fallback.
                authenticated_recovery(
                    work,
                    entry("recovered"),
                    inventory,
                    publisher_settings,
                    target_uri,
                    secret,
                    shared_secret,
                    shared_public,
                    proxy_port,
                    proxy_log,
                )

                # 6. Concurrent Nix build lock wait classifies waiter as concurrent reuse (never local reuse)
                #    and non-Git path: directory evaluate_manifest succeeds.
                concurrent_token = f"{work.name}-concurrent-{time.time_ns()}"
                with build_gate() as (conc_url, conc_entered, conc_release):
                    concurrent_info = json.loads(
                        run(
                            [
                                "nix",
                                "eval",
                                "--no-update-lock-file",
                                "--impure",
                                "--json",
                                "--expr",
                                (
                                    "let pkgs = (builtins.getFlake ("
                                    + json.dumps("git+file://" + str(ROOT))
                                    + ")).inputs."
                                    + args.nixpkgs_input
                                    + ".legacyPackages.x86_64-linux;"
                                    + " d = pkgs.runCommand "
                                    + json.dumps(concurrent_token)
                                    + " {} ''"
                                    + "${pkgs.curl}/bin/curl --fail --max-time 60 "
                                    + json.dumps(conc_url)
                                    + "; printf concurrent > $out"
                                    + "'';"
                                    + " in { drv = d.drvPath; out = d.outPath; }"
                                ),
                            ],
                            cwd=ROOT,
                        )
                    )
                    concurrent_entry = {
                        "name": "concurrent-item",
                        "drv": concurrent_info["drv"],
                        "outputs": [concurrent_info["out"]],
                        "vm": False,
                    }
                    state_builder = work / "concurrent-builder"
                    state_waiter = work / "concurrent-waiter"
                    for st in (state_builder, state_waiter):
                        st.mkdir(parents=True, exist_ok=True)
                        (st / "manifest.json").write_text(
                            json.dumps(
                                {
                                    "groups": [
                                        {
                                            "name": "concurrent",
                                            "vm": None,
                                            "kvm": False,
                                            "maxJobs": 1,
                                            "entries": [concurrent_entry],
                                        }
                                    ],
                                }
                            )
                        )
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        primary = pool.submit(run_build, [concurrent_entry], state=state_builder, phase="concurrent")
                        try:
                            assert conc_entered.wait(60), "primary build did not reach gate"
                            waiter = pool.submit(run_build, [concurrent_entry], state=state_waiter, phase="concurrent")
                            deadline = time.monotonic() + 60
                            while not list(state_waiter.glob("nix-events-*.jsonl")):
                                if waiter.done():
                                    waiter.result()
                                assert time.monotonic() < deadline, "waiter build did not initialize"
                                time.sleep(0.05)
                        finally:
                            conc_release.set()
                        primary.result(timeout=30)
                        waiter.result(timeout=30)
                primary_target = events_of_kind(state_builder, "target")[-1]
                waiter_target = events_of_kind(state_waiter, "target")[-1]
                assert primary_target["source"] == "executed" and primary_target["success"], primary_target
                assert waiter_target["success"] and waiter_target["source"] in {"executed", "local reuse", "concurrent reuse"}
                checks.expect(waiter_target["source"] == "concurrent reuse", "reuse", waiter_target)
                report.verify_results(state_builder)
                report.verify_results(state_waiter)

                # 7. Ensure pure flake evaluate_manifest strips ambient NIXPKGS_ALLOW_UNFREE / NIXPKGS_CONFIG.
                unfree_leak_project = work / "unfree-leak-project"
                init_ci_flake(
                    unfree_leak_project,
                    f"""
                    {{
                      inputs.nixpkgs.url = {json.dumps("path:" + nixpkgs_out)};
                      outputs = inputs@{{ self, nixpkgs }}:
                        let
                          pkgs = import nixpkgs {{ system = "x86_64-linux"; }};
                          ciLib = import ./infra/nix/ci.nix {{}};
                          cacheLib = import ./infra/nix/cache.nix;
                        in {{
                          lib.ci = ciLib.mkProject {{
                            flake = self;
                            inherit inputs;
                            cacheConfig = cacheLib.mkCacheConfig {{
                              target = {{
                                repository = "synthetic/unfree-leak";
                                publicKey = "synthetic-1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=";
                              }};
                            }};
                            scopes.default = {{
                              build.sample = pkgs.runCommand "{work.name}-unfree-sample" {{}} "echo ok > $out";
                              cachePolicy = {{
                                excludedPaths = [ (toString pkgs.vscode) ];
                                excludedDerivations = [];
                                bundles = [];
                                privateBuilds = [];
                              }};
                            }};
                            update = {{
                              lanes = [];
                              manualInputs = [ "nixpkgs" ];
                            }};
                          }};
                        }};
                    }}
                    """,
                )
                permissive_cfg = work / "permissive-nixpkgs-config.nix"
                permissive_cfg.write_text("{ allowUnfree = true; }\n")
                with patch.dict(
                    os.environ,
                    {
                        "NIXPKGS_ALLOW_UNFREE": "1",
                        "NIXPKGS_CONFIG": str(permissive_cfg),
                    },
                ):
                    try:
                        evaluate.evaluate_manifest(
                            project_dir=unfree_leak_project,
                            state=work / "unfree-leak-state",
                        )
                    except RuntimeError as unfree_err:
                        assert "unfree" in str(unfree_err).lower(), unfree_err
                    else:
                        raise AssertionError(
                            "evaluate_manifest allowed unconfigured unfree package via ambient NIXPKGS_*"
                        )

                # 8. Target registry outage during upload propagates failure cleanly.
                failure_state = work / "publication-failure"
                with publishing(failure_state, inventory, secret=secret, **publisher_settings) as publisher:
                    publisher.checkpoint("ready")
                    registry_process.terminate()
                    registry_process.wait(timeout=10)
                    run_build([entry("late")], state=failure_state, phase="new-output")
                    try:
                        publisher.checkpoint("unavailable-registry", finish=True)
                    except subprocess.CalledProcessError:
                        status = json.loads((failure_state / "cache/status.json").read_text())
                        assert status["result"] == "failure", status
                        failure_events = read_records(failure_state / "timings.jsonl")
                        assert any(
                            event["kind"] == "cache-upload" and event["returncode"] != 0
                            for event in failure_events
                        )
                        assert any(
                            event["kind"] == "cache-error" and event["phase"] == "unavailable-registry"
                            for event in failure_events
                        )
                        assert any(
                            event["kind"] == "cache-checkpoint"
                            and event["phase"] == "unavailable-registry"
                            and event["returncode"] != 0
                            for event in failure_events
                        )
                    else:
                        raise AssertionError("publication succeeded with an unavailable registry")

            rendered_summary = render(state)
            print(rendered_summary)
        finally:
            candidates = sorted(
                str(path) for path in Path("/nix/store").glob(f"*-{work.name}-*")
            )
            if candidates:
                subprocess.run(
                    ["nix-store", "--delete", *candidates], check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

    print(
        json.dumps({
            "result": "passed",
            "nixpkgsInput": args.nixpkgs_input,
            "scenarios": [
                "infra.lib.cache mkCacheConfig and mkPolicy evaluation",
                "local path-info Ed25519 signature provenance (file:// + shared OCI + target OCI)",
                "forged key-name and rotated-out signing key rejected and re-uploaded",
                "same-name Ed25519 key rotation and signed bootstrap archive recovery",
                "one-time signing key, nixbld isolation and authenticated private GHCR visibility",
                "live Stage 1 and Stage 2 uploads, deadline-limited drains and primary build failures",
                "private closure publication, per-tier dry runs and scoped restoration",
                "fragment name validation, publisher startup, VM planning and retry timings",
                "shared signed VM results and strict warning gates during planning and execution",
                "restricted bundle exclusion and runtime reference truncation",
                "incremental selective publication after substitution",
                "clean store multi-cache restore and zero duplicate upload on rerun",
                "authenticated cache read and interrupted NAR fallback without credential leakage",
                "multi-runner Stage 1 non-VM build, plan-vms cached skip, .drv-less Stage 2 instantiate + scoped publisher, Stage 3 prepare-exports direct cache substitution, and distributed merge-timings",
            ],
        })
    )


if __name__ == "__main__":
    main()
