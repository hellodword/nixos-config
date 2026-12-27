#!/usr/bin/env python3
"""Integration tests for local Ed25519 signature provenance, multi-source deduplication, and signed OCI cache publication."""

import argparse
import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stderr
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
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
    run([
        "nix",
        "store",
        "verify",
        "--store",
        uri,
        "--sigs-needed",
        "1",
        "--option",
        "narinfo-cache-negative-ttl",
        "0",
        "--option",
        "trusted-public-keys",
        public,
        "--option",
        "extra-trusted-public-keys",
        "",
        *roots,
    ])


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
def build_gate():
    entered, release = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            entered.set()
            self.send_response(200 if release.wait(240) else 504)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/continue", entered, release
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join()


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

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            headers = (
                {"Authorization": self.headers["Authorization"]}
                if "Authorization" in self.headers
                else {}
            )
            with urlopen(Request(origin + self.path, headers=headers), timeout=30) as response:
                content = response.read()
                self.send_response(response.status)
                for name, value in response.headers.items():
                    if name.lower() not in ("transfer-encoding", "connection", "content-length"):
                        self.send_header(name, value)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                if self.path.startswith("/nar/"):
                    interruptions.append(self.path)
                    content = content[: len(content) // 2]
                self.wfile.write(content)
                self.close_connection = True

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", interruptions
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def authenticated_recovery(
    work,
    entry,
    inventory,
    publisher_settings,
    target_uri,
    secret,
    shared_secret,
    shared_public,
    proxy_port,
    proxy_log,
):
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
        push = [
            "oranc",
            "push",
            "--registry",
            registry,
            "--repository",
            "synthetic/source",
            "--no-ssl",
        ]
        run([*push, "initialize", "--priority", "41"], env=os.environ | credentials)
        run([*push, "--no-closure"], input=(output_path + "\n").encode(), env=os.environ | credentials)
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
            dedup_pub = cache.Publisher(
                auth_dedup_state,
                {
                    **publisher_settings,
                    "inventory": {
                        "outputs": [output_path],
                        "derivations": [],
                        "excluded": [],
                    },
                },
                signing_key=cache.consume_signing_key_file(one_time_key(auth_dedup_state, secret)),
            )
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
                patch.dict(
                    os.environ,
                    {
                        "NIX_CONFIG": config
                        + f"substituters = {uri}\nextra-substituters =\nfallback = true\ndownload-attempts = 1\n"
                    },
                ),
            ):
                run_build([entry], state=state, phase="dependencies")
                publisher.checkpoint("recovery", finish=True)
                target = [
                    event
                    for event in read_records(state / "timings.jsonl")
                    if event["kind"] == "target"
                ][-1]
                assert interruptions and target["source"] == "executed" and target["success"], {
                    "interruptedDownloads": interruptions,
                    "target": target,
                }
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
        try:
            report.verify_results(coordinator)
        except RuntimeError as error:
            assert "Missing cache publication checkpoint" in str(error) and "private" in str(error)
        else:
            raise AssertionError("A public checkpoint acknowledged a private dry run")
        next(e for e in missing if e["kind"] == "target").pop("upgradeResult")
        (coordinator / "timings.jsonl").write_text("".join(json.dumps(e) + "\n" for e in missing))
        try:
            report.verify_results(coordinator)
        except ValueError as error:
            assert entry["name"] in str(error)
        else:
            raise AssertionError("Accepted an upgrade warning without the required VM result")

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
        try:
            build.plan_vms(state=strict_state)
        except subprocess.CalledProcessError:
            assert valid_paths([output]) == {output}
        else:
            raise AssertionError("Strict planning accepted a cached VM warning")
        try:
            build.build_group(state=strict_state, group_name="suite")
        except RuntimeError:
            log, = (strict_state / "logs/candidate/suite").glob("*.log")
            assert "Fixture warning" in log.read_text()
        else:
            raise AssertionError("Strict VM execution accepted an upgrade warning")


@contextmanager
def expect_error(error_type, text):
    try:
        yield
    except error_type as error:
        assert text in str(error), error
    else:
        raise AssertionError(f"Expected {error_type.__name__} containing {text!r}")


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
    for mode in (0o400, 0o640, 0o644, 0o700):
        one_time_key(state, secret).chmod(mode)
        with expect_error(RuntimeError, "0600"):
            cache.consume_signing_key_file(once)
        assert not once.exists()
    once.symlink_to(secret)
    with expect_error(RuntimeError, "Cannot open"):
        cache.consume_signing_key_file(once)
    assert secret.read_text() == "fixture-key\n"
    once.unlink()
    os.mkfifo(once, mode=0o600)
    with expect_error(RuntimeError, "regular file"):
        cache.consume_signing_key_file(once)
    once.unlink()
    for uid, gid in ((1, 0), (0, 1)):
        one_time_key(state, secret)
        info = Mock(st_mode=once.stat().st_mode, st_uid=uid, st_gid=gid)
        with patch.object(cache.os, "fstat", return_value=info), expect_error(RuntimeError, "root:root"):
            cache.consume_signing_key_file(once, require_root_owner=True)


def check_ghcr_visibility():
    requests, responses = [], deque()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers))
            status, payload = responses.popleft()
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/redirect")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def log_message(self, *args):
            pass

    check = cache.assert_ghcr_repository_private
    repo = "fixture/cache/nested"
    private = {"visibility": "private"}
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        api = f"http://127.0.0.1:{server.server_port}/api/"
        try:
            with patch.dict(os.environ, {"GITHUB_API_URL": api, "ORANC_PASSWORD": "", "GITHUB_TOKEN": ""}):
                with expect_error(RuntimeError, "token"):
                    check(repo)
                for invalid in ("", "owner", "/name", "owner/", "../name", "owner//name", "owner/../name"):
                    with expect_error(RuntimeError, "GHCR"):
                        check(invalid, token="fixture")
                assert requests == []
                responses.extend([(200, private), (404, {}), (200, private)])
                with patch.dict(os.environ, {"GITHUB_TOKEN": "fallback"}):
                    check(repo)
                    with patch.dict(os.environ, {"ORANC_PASSWORD": "registry"}):
                        check(repo)
                assert [path for path, _ in requests] == [
                    f"/api/{kind}/fixture/packages/container/cache%2Fnested" for kind in ("users", "users", "orgs")
                ]
                for (_, headers), token in zip(requests, ("fallback", "registry", "registry"), strict=True):
                    assert headers["Authorization"] == f"Bearer {token}"
                    assert headers["Accept"] == "application/vnd.github+json"
                    assert headers["X-GitHub-Api-Version"] == "2022-11-28"
                    assert headers["User-Agent"] == "nix-ci"
                for status, payload in [
                    (200, {"visibility": "public"}), (200, {"visibility": "internal"}), (200, {}), (200, []),
                    (201, private), (302, private), (401, {}), (403, {}), (404, {}), (500, {}),
                ]:
                    requests.clear()
                    responses.append((status, payload))
                    if status == 404:
                        responses.append((404, {}))
                    with expect_error(RuntimeError, "GitHub Packages"):
                        check(repo, token="explicit", api_url=api)
                    assert requests[0][1]["Authorization"] == "Bearer explicit"
                    assert len(requests) == (2 if status == 404 else 1) and not responses
                requests.clear()
                with expect_error(TimeoutError, "deadline"):
                    check(repo, token="fixture", deadline=time.monotonic() - 1)
                assert not requests
        finally:
            server.shutdown()
            thread.join()


def check_stage_drains(work, secret, public):
    """Realize a subset without hook events and exercise both stages' finally blocks."""
    paths = [f"/nix/store/fixture-{i}" for i in range(68)]
    manifest = {
        "groups": [{"name": "dependencies", "entries": []}, {"name": "suite", "vm": "nixos", "entries": []}],
        "cache": {"mode": "incremental", "registry": "fixture", "repository": "fixture/cache", "publicKey": public},
    }

    def scenario(stage, build_fails, push_fails):
        state = work / f"{stage}-{build_fails}-{push_fails}"
        cache.atomic_json(state / "manifest.json", manifest)
        once = one_time_key(state, secret)
        realized, pushes = set(), []
        live = [f"/nix/store/live-{i}" for i in range(16)] if not (build_fails or push_fails) else []
        uploaded = threading.Event()
        clock = Mock()
        clock.monotonic.return_value = 100
        errors = io.StringIO()

        def execute(*args, **kwargs):
            assert not once.exists() and "ORANC_SIGNING_KEY" not in os.environ
            assert (state / "cache/post-build-hook").stat().st_mode & 0o111
            assert kwargs["phase"] == stage
            if live:
                cache.atomic_json(state / "cache/queue/live.json", {"drv": "/nix/store/live.drv", "outputs": live})
                assert uploaded.wait(5), "No incremental publication while the build was running"
            realized.update(paths[:-1])
            if build_fails:
                raise RuntimeError("primary build failure")

        def push(command, *, input, env, timeout, **kwargs):
            assert command[:2] == ["oranc", "push"]
            assert env["ORANC_SIGNING_KEY"] == secret.read_text().strip()
            assert "ORANC_SIGNING_KEY" not in os.environ
            if threading.current_thread().daemon:
                assert set(input.splitlines()) == set(live) and command[-1] == "4"
                uploaded.set()
                return subprocess.CompletedProcess(command, 0)
            assert not (state / "cache/post-build-hook").exists()
            pushes.append((input.splitlines(), timeout, command[-1]))
            clock.monotonic.return_value += 17
            if push_fails and len(pushes) == 2:
                raise subprocess.TimeoutExpired(command, timeout)
            return subprocess.CompletedProcess(command, 0)

        def query(command, **kwargs):
            if command == ["nix", "config", "show", "build-users-group"]:
                return "nixbld"
            assert command == ["nix", "key", "convert-secret-to-public"] and not once.exists()
            return public

        def run_stage():
            if stage == "dependencies":
                build.run_all_groups(state=state, publish=True, signing_key_file=once)
            else:
                build.build_group(state=state, group_name=stage, publish=True, signing_key_file=once)

        with (
            patch.object(cache, "time", clock),
            patch.object(cache, "output", query),
            patch.object(cache, "prepare_inventory", return_value={
                "derivations": ["live.drv"], "outputs": paths + live, "excluded": [],
            }),
            patch.object(cache, "valid_paths", side_effect=lambda candidates, **kw: realized.intersection(candidates)),
            patch.object(cache, "path_info", side_effect=lambda batch, **kw: {
                p: {"narSize": 1, "references": []} for p in batch
            }),
            patch.object(build, "run_build", execute),
            patch.object(cache.subprocess, "run", push),
            redirect_stderr(errors),
        ):
            if build_fails:
                with expect_error(RuntimeError, "primary build failure"):
                    run_stage()
            elif push_fails:
                with expect_error(TimeoutError, "oranc push timed out"):
                    run_stage()
            else:
                run_stage()
        assert [(len(batch), timeout, parallel) for batch, timeout, parallel in pushes] == [
            (64, 720, "4"), (3, 703, "3"),
        ]
        assert set(pushes[0][0] + pushes[1][0]) == realized
        assert set(json.loads((state / "published-paths.json").read_text())) == (
            set(pushes[0][0]) if push_fails else realized | set(live)
        )
        status = json.loads((state / "cache/status.json").read_text())
        assert status["result"] == ("failure" if push_fails else "success")
        event = read_records(state / "timings.jsonl")[-1]
        assert event == {
            "kind": "cache-checkpoint", "phase": f"publish-{stage}", "tier": "public",
            "seconds": 34, "returncode": int(push_fails),
        }
        if push_fails:
            for text in (errors.getvalue(), (state / "publisher.log").read_text()):
                assert "TimeoutError" in text and secret.read_text().strip() not in text


    for stage in ("dependencies", "suite"):
        for build_fails, push_fails in ((False, False), (True, False), (False, True), (True, True)):
            scenario(stage, build_fails, push_fails)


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
            env=os.environ | {"XDG_CONFIG_HOME": str(config_home)}, capture_output=True,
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
    with redirect_stderr(io.StringIO()), expect_error(RuntimeError, "ORANC_SIGNING_KEY"):
        with cache.publishing(state, signing_key_file=one_time_key(state, secret)):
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
        invalid = subprocess.run(["nix-ci", "--state", str(state), *args], capture_output=True)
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
    ):
        with cache.publishing(state, signing_key_file=one_time_key(state, secret)) as publisher:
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
    for tool in ("nix", "python3", "jq", "cat", "find", "rm", "chown", "chmod", "stat", "mktemp", "cmp"):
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
  [[ "$(stat -c %a "$1")" == 600 ]]
  cmp "$EXPECTED_KEY_FILE" "$1"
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
    assert subprocess.run(stage, env=signed | {"FAIL_START": "1"}).returncode == 42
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
    # Verify production cache-config.nix renders expected scopes via infra.lib.cache.
    production_caches = json.loads(
        run([
            "nix",
            "eval",
            "--store",
            "dummy://",
            "--json",
            "--file",
            str(ROOT / "nix/cache-config.nix"),
            "--apply",
            "c: { inherit (c) publicSettings; localUri = c.local.uri; ciUri = c.ci.uri; }",
        ])
    )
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
        check_build_diagnostics(rroot / "diagnostics")
        empty_state = rroot / "missing-manifest"
        empty_state.mkdir()
        try:
            report.verify_results(empty_state)
        except RuntimeError as err:
            assert "manifest not found" in str(err).lower(), err
        else:
            raise AssertionError("verify_results accepted a directory without manifest.json")

        zero_state = rroot / "zero-targets"
        zero_state.mkdir()
        (zero_state / "manifest.json").write_text(json.dumps({"groups": []}))
        try:
            report.verify_results(zero_state)
        except RuntimeError as err:
            assert "no required ci targets" in str(err).lower(), err
        else:
            raise AssertionError("verify_results accepted an empty manifest")

        dup_state = rroot / "duplicate-names"
        dup_state.mkdir()
        drv_a = "/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-vscode-1.drv"
        drv_b = "/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-vscode-2.drv"
        out_a = ["/nix/store/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-vscode-1"]
        out_b = ["/nix/store/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-vscode-2"]
        dup_manifest = {
            "groups": [
                {
                    "name": "private",
                    "vm": None,
                    "kvm": False,
                    "maxJobs": 1,
                    "entries": [
                        {"name": "vscode", "drv": drv_a, "outputs": out_a, "vm": False},
                        {"name": "vscode", "drv": drv_b, "outputs": out_b, "vm": False},
                    ],
                }
            ]
        }
        (dup_state / "manifest.json").write_text(json.dumps(dup_manifest))
        report.record(dup_state, {"pass": "candidate", "phase": "private", "attempt": "a1", "kind": "build-start", "started": "2026-01-01T00:00:00Z", "log": "logs/a1.log"})
        report.record(dup_state, {"pass": "candidate", "phase": "private", "attempt": "a1", "kind": "target", "name": "vscode", "drv": drv_a, "outputs": out_a, "source": "failed", "success": False})
        report.record(dup_state, {"pass": "candidate", "phase": "private", "attempt": "a1", "kind": "target", "name": "vscode", "drv": drv_b, "outputs": out_b, "source": "executed", "success": True})
        report.record(dup_state, {"pass": "candidate", "phase": "private", "attempt": "a1", "kind": "build", "started": "2026-01-01T00:00:00Z", "seconds": 1.0, "returncode": 0})
        try:
            report.verify_results(dup_state)
        except RuntimeError as err:
            assert "vscode (aaaaaaaaaaaa)" in str(err), err
        else:
            raise AssertionError("second same-name target overwrote failed first target")

        report.record(dup_state, {"pass": "candidate", "phase": "private", "attempt": "a2", "kind": "build-start", "started": "2026-01-01T00:01:00Z", "log": "logs/a2.log"})
        report.record(dup_state, {"pass": "candidate", "phase": "private", "attempt": "a2", "kind": "target", "name": "vscode", "drv": drv_a, "outputs": out_a, "source": "executed", "success": True})
        report.record(dup_state, {"pass": "candidate", "phase": "private", "attempt": "a2", "kind": "target", "name": "vscode", "drv": drv_b, "outputs": out_b, "source": "executed", "success": True})
        report.record(dup_state, {"pass": "candidate", "phase": "private", "attempt": "a2", "kind": "build", "started": "2026-01-01T00:01:00Z", "seconds": 1.0, "returncode": 0})
        report.verify_results(dup_state)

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
        expression = (
            "{ valid = import "
            + fixture["child"]["drv"]
            + '; broken = throw "synthetic evaluation failure"; }'
        )
        try:
            evaluate.evaluate_jobs(
                ["nix-eval-jobs", "--workers", "1", "--max-memory-size", "512", "--impure", "--expr", expression],
                {"valid", "broken"},
                evaluation_state,
                cwd=ROOT,
            )
        except RuntimeError as error:
            assert "broken" in str(error), error
            rows = read_records(evaluation_state / "evaluation.jsonl")
            assert any(row.get("attr") == "broken" and row.get("error") for row in rows)
            assert any(row.get("attr") == "valid" and row.get("drvPath") for row in rows)
        else:
            raise AssertionError("an evaluation error was accepted as a successful inventory")

        def entry(name, **kwargs):
            return {
                "name": name,
                "drv": fixture[name]["drv"],
                "outputs": [fixture[name]["path"]],
                **kwargs,
            }

        state = work / "metrics"
        test = entry("root", vm=True)
        dependency_names = (
            "bundle",
            "driver",
            "child",
            "large",
            "largePeer",
            "publicLocal",
            "sharedOci",
            "forgedSigned",
        )
        dependencies = [entry(name) for name in dependency_names]
        manifest = {
            "roots": [
                fixture[name]["drv"]
                for name in (
                    "root",
                    "localOnly",
                    "vmLauncher",
                    "vmVerdict",
                    "late",
                    "recovered",
                    "endPhaseItem",
                )
            ],
            "groups": [
                {
                    "name": "dependencies",
                    "vm": None,
                    "kvm": False,
                    "maxJobs": 2,
                    "entries": dependencies,
                },
                {
                    "name": "vm-fixture",
                    "vm": "nixos",
                    "kvm": False,
                    "maxJobs": 1,
                    "entries": [test],
                },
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
        inventory["outputs"] = [
            path for path in inventory["outputs"] if f"-{work.name}-" in path
        ]
        inventory["derivations"] = [
            drv for drv in inventory["derivations"] if f"-{work.name}-" in drv
        ]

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

            # Key 1: target cache key
            secret = work / "target.secret"
            secret.write_bytes(run(["nix", "key", "generate-secret", "--key-name", "synthetic-target-1"]))
            secret.chmod(0o600)
            public = run(["nix", "key", "convert-secret-to-public"], input=secret.read_bytes()).decode().strip()
            check_runner(work / "runner", fixture["bootstrap"], secret, public)

            # Key 2: public file:// cache key
            upstream_secret = work / "upstream.secret"
            upstream_secret.write_bytes(
                run(["nix", "key", "generate-secret", "--key-name", "synthetic-public-1"])
            )
            upstream_secret.chmod(0o600)
            upstream_public = (
                run(["nix", "key", "convert-secret-to-public"], input=upstream_secret.read_bytes())
                .decode()
                .strip()
            )
            check_publisher_startup(work / "startup", secret, public, upstream_public)
            check_stage_drains(work / "drains", secret, public)
            check_upgrade_cache(
                work, entry("upgradeVm", vm=True), entry("strictVm", vm=True),
                upstream_secret, upstream_public, fixture["publicLocal"]["path"],
            )

            # Key 3: secondary shared OCI cache key (simulating core repo GHCR cache)
            shared_secret = work / "shared.secret"
            shared_secret.write_bytes(
                run(["nix", "key", "generate-secret", "--key-name", "synthetic-shared-oci-1"])
            )
            shared_secret.chmod(0o600)
            shared_public = (
                run(["nix", "key", "convert-secret-to-public"], input=shared_secret.read_bytes())
                .decode()
                .strip()
            )

            # Populate publicLocal into file:// public cache and verify file:// binary-cache
            # roundtrip preserves upstream signatures (matching CI's oranc bootstrap archive).
            public_uri = (work / "public-cache").as_uri()
            run([
                "nix",
                "copy",
                "--to",
                f"{public_uri}?secret-key={upstream_secret}&compression=none",
                fixture["publicLocal"]["path"],
            ])
            bootstrap_cache = work / "bootstrap-cache"
            run([
                "nix",
                "copy",
                "--to",
                f"{bootstrap_cache.as_uri()}?secret-key={upstream_secret}&compression=none",
                fixture["publicLocal"]["path"],
            ])
            run([
                "nix",
                "copy",
                "--to",
                f"{bootstrap_cache.as_uri()}?compression=none",
                fixture["forgedSigned"]["path"],
            ])
            run(["nix-store", "--delete", fixture["publicLocal"]["path"], fixture["forgedSigned"]["path"]])
            config = f"trusted-public-keys = {upstream_public}\nrequire-sigs = true\nsubstituters =\n"
            with patch.dict(os.environ, {"NIX_CONFIG": config}):
                restore = ["nix", "copy", "--from", bootstrap_cache.as_uri()]
                run([*restore, fixture["publicLocal"]["path"]])
                assert cache.closure_signed(fixture["publicLocal"]["path"])
                rejected = subprocess.run([*restore, fixture["forgedSigned"]["path"]], capture_output=True)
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

            # Sign forgedSigned in local /nix/store with BOTH a forged key impersonating
            # cache.nixos.org-1 and a rotated-out old target key (synthetic-target-0).
            # In-memory Ed25519 verification against trusted_public_keys must reject both
            # and upload forgedSigned with the active target key.
            forged_nixos_org = work / "forged-nixos-org.secret"
            forged_nixos_org.write_bytes(
                run(["nix", "key", "generate-secret", "--key-name", "cache.nixos.org-1"])
            )
            forged_nixos_org.chmod(0o600)
            rotated_old_secret = work / "rotated-old.secret"
            rotated_old_secret.write_bytes(
                run(["nix", "key", "generate-secret", "--key-name", "synthetic-target-0"])
            )
            rotated_old_secret.chmod(0o600)
            for key_file in (forged_nixos_org, rotated_old_secret):
                run([
                    "nix",
                    "store",
                    "sign",
                    "--key-file",
                    str(key_file),
                    fixture["forgedSigned"]["path"],
                ])

            proxy_log = work / "oranc.log"
            with (
                patch.dict(os.environ, {"RUST_LOG": "oranc=info,oranc::registry=debug"}),
                local_registry(work) as (registry_process, registry_port),
                local_oranc(proxy_log) as (_, proxy_port),
            ):
                shared_uri = (
                    f"http://127.0.0.1:{proxy_port}/127.0.0.1:{registry_port}/synthetic/shared-core"
                )
                target_uri = (
                    f"http://127.0.0.1:{proxy_port}/127.0.0.1:{registry_port}/synthetic/cache-test"
                )

                # Initialize secondary shared OCI cache first, verify configure_client skips uninitialized target
                # when publish=False, then initialize target cache and verify configure_client includes all tiers.
                run([
                    "oranc",
                    "push",
                    "--registry",
                    f"127.0.0.1:{registry_port}",
                    "--repository",
                    "synthetic/shared-core",
                    "--no-ssl",
                    "initialize",
                    "--priority",
                    "41",
                ])
                cfg_client_state = work / "configure-client-state"
                cfg_client_state.mkdir()
                (cfg_client_state / "nix-base.conf").write_text(
                    "experimental-features = nix-command flakes\n"
                    "substituters = https://cache.nixos.org\n"
                    "trusted-public-keys = cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY=\n"
                )
                (cfg_client_state / "manifest.json").write_text(
                    json.dumps({
                        "cache": {
                            "targetUri": target_uri,
                            "readSubstituters": [public_uri, shared_uri, target_uri],
                            "trustedPublicKeys": [upstream_public, shared_public, public],
                        }
                    })
                )
                assert cache.configure_client(cfg_client_state, publish=False) == [
                    public_uri,
                    shared_uri,
                ]
                assert (
                    f"substituters = {public_uri} {shared_uri}"
                    in (cfg_client_state / "nix.conf").read_text()
                )

                run([
                    "oranc",
                    "push",
                    "--registry",
                    f"127.0.0.1:{registry_port}",
                    "--repository",
                    "synthetic/cache-test",
                    "--no-ssl",
                    "initialize",
                    "--priority",
                    "41",
                ])
                assert cache.configure_client(cfg_client_state, publish=True) == [
                    public_uri,
                    shared_uri,
                    target_uri,
                ]
                assert (
                    f"substituters = {public_uri} {shared_uri} {target_uri}"
                    in (cfg_client_state / "nix.conf").read_text()
                )

                # Upload sharedOci ONLY to secondary shared OCI cache, then delete its local
                # store path so nix build substitutes it with a verified upstream signature.
                run(
                    [
                        "oranc",
                        "push",
                        "--registry",
                        f"127.0.0.1:{registry_port}",
                        "--repository",
                        "synthetic/shared-core",
                        "--no-ssl",
                        "--no-closure",
                    ],
                    input=(fixture["sharedOci"]["path"] + "\n").encode(),
                    env=os.environ | {"ORANC_SIGNING_KEY": shared_secret.read_text().strip()},
                )
                run(["nix-store", "--delete", fixture["sharedOci"]["path"]])

                with urlopen(target_uri + "/nix-cache-info", timeout=10) as response:
                    assert b"StoreDir: /nix/store" in response.read()

                read_substituters = [public_uri, shared_uri, target_uri]
                real_nixos_org_key = (
                    "cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY="
                )
                trusted_public_keys = [
                    real_nixos_org_key,
                    upstream_public,
                    shared_public,
                    public,
                ]
                publisher_settings = dict(
                    public_key=public,
                    registry=f"127.0.0.1:{registry_port}",
                    repository="synthetic/cache-test",
                    trusted_public_keys=trusted_public_keys,
                    no_ssl=True,
                )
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
                    events = read_records(state / "timings.jsonl")
                    publications = [event for event in events if event["kind"] == "publication"]
                    path_records = read_records(state / "publication-paths.jsonl")
                    excluded_paths = {
                        path
                        for row in path_records
                        if row["stage"] == "selection"
                        for path in row["excluded"]
                    }
                    upstream_hit_paths = {
                        path
                        for row in path_records
                        if row["stage"] == "upload"
                        for path in row["upstreamHits"]
                    }
                    assert excluded_paths == {
                        fixture[name]["path"] for name in ("source", "restricted", "bundle")
                    }
                    assert upstream_hit_paths == {
                        fixture[name]["path"] for name in ("publicLocal", "sharedOci")
                    }
                    checks.expect(sum(event["excluded"] for event in publications) == len(excluded_paths), "metrics")
                    checks.expect(sum(event["upstreamHits"] for event in publications) == len(upstream_hit_paths), "metrics")

                # 2. Wrapper reference truncation test.
                wrapper_state = work / "wrapper-exclusion"
                wrapper_state.mkdir()
                wrapper_publisher = cache.Publisher(
                    wrapper_state,
                    {
                        "inventory": {
                            "outputs": [fixture["excludedWrapper"]["path"]],
                            "derivations": [],
                            "excluded": [fixture["excludedWrapper"]["path"]],
                        },
                        **publisher_settings,
                    },
                    signing_key=cache.consume_signing_key_file(one_time_key(wrapper_state, secret)),
                )
                wrapper_publisher.discover([fixture["excludedWrapper"]["path"]])
                assert fixture["innerPayload"]["path"] not in wrapper_publisher.seen
                assert not wrapper_publisher.pending

                # 3. Incremental publisher skips substituted paths and uploads only newly built outputs
                #    after clean-store substitution of previously published paths + fresh build of endPhaseItem.
                run([
                    "nix-store",
                    "--delete",
                    *[
                        fixture[name]["path"]
                        for name in (
                            "root",
                            "driver",
                            "child",
                            "large",
                            "largePeer",
                            "forgedSigned",
                            "runtimeInput",
                            "referencedLocal",
                            "publicLocal",
                            "sharedOci",
                        )
                    ],
                ])
                with patch.dict(os.environ, {"NIX_CONFIG": client_nix_config}):
                    run([
                        "nix",
                        "build",
                        "--no-link",
                        fixture["root"]["drv"] + "^*",
                        fixture["driver"]["drv"] + "^*",
                        fixture["endPhaseItem"]["drv"] + "^*",
                    ])

                eop_state = work / "post-substitute"
                eop_manifest = {
                    "roots": [
                        fixture["root"]["drv"],
                        fixture["localOnly"]["drv"],
                        fixture["endPhaseItem"]["drv"],
                    ],
                    "cache": {
                        "registry": f"127.0.0.1:{registry_port}",
                        "repository": "synthetic/cache-test",
                        "publicKey": public,
                        "mode": "incremental",
                        "targetUri": target_uri,
                        "readSubstituters": read_substituters,
                        "trustedPublicKeys": trusted_public_keys,
                        "excludedPaths": [fixture[name]["path"] for name in ("source", "restricted")],
                        "excludedDerivations": [fixture["restricted"]["drv"]],
                        "bundles": [fixture["bundle"]["drv"]],
                    },
                }
                eop_state.mkdir()
                eop_cfg = cache.build_publisher_configuration(eop_manifest, no_ssl=True)
                eop_cfg["inventory"]["outputs"] = [
                    path for path in eop_cfg["inventory"]["outputs"] if f"-{work.name}-" in path
                ]
                with publishing(eop_state, eop_cfg["inventory"], secret=secret, **publisher_settings) as publisher:
                    publisher.checkpoint("post-substitute", finish=True)
                eop_published = json.loads((eop_state / "published-paths.json").read_text())
                eop_pubs = [
                    e for e in read_records(eop_state / "timings.jsonl") if e["kind"] == "publication"
                ]
                eop_path_records = read_records(eop_state / "publication-paths.jsonl")
                eop_upstream_paths = {
                    path
                    for row in eop_path_records
                    if row["stage"] == "upload"
                    for path in row["upstreamHits"]
                }
                eop_target_paths = {
                    path
                    for row in eop_path_records
                    if row["stage"] == "upload"
                    for path in row["targetHits"]
                }
                assert eop_upstream_paths == {
                    fixture[name]["path"] for name in ("publicLocal", "sharedOci")
                }
                assert eop_target_paths == {
                    fixture[name]["path"]
                    for name in (
                        "root",
                        "driver",
                        "child",
                        "large",
                        "largePeer",
                        "forgedSigned",
                        "runtimeInput",
                        "referencedLocal",
                    )
                }
                fresh = fixture["endPhaseItem"]["path"]
                assert fresh in eop_published and set(eop_published) <= eop_target_paths | {fresh}
                checks.expect(eop_published == [fresh], "reuse", eop_published)
                checks.expect(sum(e["upstreamHits"] for e in eop_pubs) == len(eop_upstream_paths), "metrics")
                checks.expect(sum(e["targetHits"] for e in eop_pubs) == len(eop_target_paths), "metrics")

                # 4. Clean store restoration across ALL THREE caches (file:// public, shared OCI, target OCI)
                #    via infra/scripts/nix-cache.sh install, followed by a zero-upload verification pass.
                restore_paths = [
                    fixture[name]["path"]
                    for name in (
                        "root",
                        "driver",
                        "child",
                        "large",
                        "largePeer",
                        "forgedSigned",
                        "runtimeInput",
                        "referencedLocal",
                        "endPhaseItem",
                        "publicLocal",
                        "sharedOci",
                    )
                ]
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
                    assert set(json.loads(duplicate_receipt.read_text())) <= eop_target_paths | {fresh}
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
                    priority_pub = cache.Publisher(
                        priority_state,
                        {
                            "inventory": {
                                "outputs": [
                                    fixture["mediumRegular"]["path"],
                                    fixture["tinyRegular"]["path"],
                                ],
                                "derivations": [],
                                "excluded": [],
                            },
                            **publisher_settings,
                        },
                        signing_key=cache.consume_signing_key_file(one_time_key(priority_state, secret)),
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
                run([
                    "oranc", "push", "--registry", publisher_settings["registry"],
                    "--repository", "synthetic/private", "--no-ssl", "initialize", "--priority", "41",
                ])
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

                def assert_absent_from_cache(uri, paths, public_key):
                    for store_path in paths:
                        probe_res = subprocess.run(
                            [
                                "nix",
                                "store",
                                "verify",
                                "--store",
                                uri,
                                "--sigs-needed",
                                "1",
                                "--option",
                                "narinfo-cache-negative-ttl",
                                "0",
                                "--option",
                                "trusted-public-keys",
                                public_key,
                                "--option",
                                "extra-trusted-public-keys",
                                "",
                                store_path,
                            ],
                            capture_output=True,
                            text=True,
                        )
                        assert probe_res.returncode != 0, (
                            f"Excluded path was unexpectedly published to {uri}: {store_path}"
                        )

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

                # Upload untrusted-vm to target_uri signed ONLY with rotated_old_secret (NOT trusted!),
                # then delete untrusted-vm and untrusted-vm-driver from /nix/store so `--dry-run` sees
                # the narinfo while `plan_vms` rejects the untrusted signature and recovers the driver!
                run(["nix", "build", "--no-link", untrusted_vm_entry["drv"] + "^*"])
                run(
                    [
                        "oranc",
                        "push",
                        "--registry",
                        f"127.0.0.1:{registry_port}",
                        "--repository",
                        "synthetic/cache-test",
                        "--no-ssl",
                        "--no-closure",
                    ],
                    input=(untrusted_vm_path + "\n").encode(),
                    env=os.environ | {"ORANC_SIGNING_KEY": rotated_old_secret.read_text().strip()},
                )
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
                stage1_inv = {
                    "private": stage1_cfg["inventory"]["private"],
                    "outputs": [
                        p for p in stage1_cfg["inventory"]["outputs"] if f"-{work.name}-" in p
                    ],
                    "derivations": [
                        d for d in stage1_cfg["inventory"]["derivations"] if f"-{work.name}-" in d
                    ],
                    "excluded": stage1_cfg["inventory"]["excluded"],
                }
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

                    # Simulate fresh Stage 2 runner /nix/store with ZERO Stage 1 .drv files or local outputs!
                    stage2_evict_list = [
                        uncached_vm_drv,
                        raw_vm["drv"],
                        uncached_driver_drv,
                        untrusted_vm_drv,
                        untrusted_driver_drv,
                        export_oci_drv,
                        export_cli_drv,
                        delta_bundle_drv,
                        fixture["restricted"]["drv"],
                        fixture["child"]["drv"],
                        fixture["sharedOci"]["drv"],
                        fixture["publicLocal"]["drv"],
                        uncached_vm_path,
                        uncached_driver_path,
                        untrusted_vm_path,
                        untrusted_driver_path,
                        export_oci_path,
                        export_cli_path,
                        delta_bundle_path,
                        fixture["restricted"]["path"],
                        fixture["child"]["path"],
                        fixture["sharedOci"]["path"],
                        fixture["publicLocal"]["path"],
                    ]
                    evict_synthetic_store_paths(stage2_evict_list)
                    assert (
                        valid_paths([
                            uncached_vm_drv,
                            uncached_driver_drv,
                            untrusted_vm_drv,
                            untrusted_driver_drv,
                            export_oci_drv,
                            export_cli_drv,
                            delta_bundle_drv,
                            fixture["restricted"]["drv"],
                            uncached_vm_path,
                            uncached_driver_path,
                            untrusted_vm_path,
                            untrusted_driver_path,
                            export_oci_path,
                            export_cli_path,
                            delta_bundle_path,
                            fixture["restricted"]["path"],
                            fixture["child"]["path"],
                            fixture["sharedOci"]["path"],
                            fixture["publicLocal"]["path"],
                        ])
                        == set()
                    )

                    # Reproduces the missing-.drv failure if publisher starts before `nix-ci instantiate`:
                    try:
                        cache.build_publisher_configuration(
                            stage1_manifest,
                            group_name="vm-uncached",
                            no_ssl=True,
                        )
                    except subprocess.CalledProcessError:
                        pass
                    else:
                        raise AssertionError(
                            "build_publisher_configuration unexpectedly succeeded on missing .drv"
                        )

                    # Stage 2 runner 1: `vm-uncached` targeted instantiation + scoped publisher + VM build.
                    stage2_state = work / "multi-runner-stage2-vm-uncached"
                    stage2_state.mkdir()
                    shutil.copyfile(stage1_state / "manifest.json", stage2_state / "manifest.json")
                    run([
                        sys.executable,
                        "-B",
                        str(ROOT / "infra/ci"),
                        "instantiate",
                        "--state",
                        str(stage2_state),
                        "--project-dir",
                        str(prepares_project),
                        "--group",
                        "vm-uncached",
                    ])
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
                    stage2_inv = {
                        "private": stage2_cfg["inventory"]["private"],
                        "outputs": [
                            p for p in stage2_cfg["inventory"]["outputs"] if f"-{work.name}-" in p
                        ],
                        "derivations": [
                            d
                            for d in stage2_cfg["inventory"]["derivations"]
                            if f"-{work.name}-" in d
                        ],
                        "excluded": stage2_cfg["inventory"]["excluded"],
                    }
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

                    # Stage 2 runner 2: `vm-untrusted` targeted instantiation (falling back to manifest projectDir) + VM build.
                    stage2_untrusted = work / "multi-runner-stage2-vm-untrusted"
                    stage2_untrusted.mkdir()
                    shutil.copyfile(stage1_state / "manifest.json", stage2_untrusted / "manifest.json")
                    assert valid_paths([untrusted_vm_drv]) == set()
                    run([
                        sys.executable,
                        "-B",
                        str(ROOT / "infra/ci"),
                        "instantiate",
                        "--state",
                        str(stage2_untrusted),
                        "--group",
                        "vm-untrusted",
                    ])
                    assert valid_paths([untrusted_vm_drv]) == {untrusted_vm_drv}
                    assert valid_paths([export_oci_drv, export_cli_drv]) == set()
                    build.build_group(state=stage2_untrusted, group_name="vm-untrusted")
                    assert Path(untrusted_vm_path).read_text() == "untrusted-vm-pass"

                    # Verify `nix-ci instantiate --group private` re-instantiates deleted privateBuilds .drv files.
                    evict_synthetic_store_paths([fixture["restricted"]["drv"]])
                    assert valid_paths([fixture["restricted"]["drv"]]) == set()
                    run([
                        sys.executable,
                        "-B",
                        str(ROOT / "infra/ci"),
                        "instantiate",
                        "--state",
                        str(stage2_state),
                        "--group",
                        "private",
                    ])
                    assert valid_paths([fixture["restricted"]["drv"]]) == {
                        fixture["restricted"]["drv"]
                    }

                    # Simulate fresh Stage 3 `finalize` runner /nix/store with ZERO export .drvs or outputs!
                    evict_synthetic_store_paths([
                        export_oci_drv,
                        export_oci_path,
                        export_cli_drv,
                        export_cli_path,
                        delta_bundle_drv,
                        delta_bundle_path,
                        fixture["restricted"]["drv"],
                        fixture["restricted"]["path"],
                        fixture["child"]["drv"],
                        fixture["child"]["path"],
                        fixture["sharedOci"]["path"],
                    ])
                    assert (
                        valid_paths([
                            export_oci_drv,
                            export_oci_path,
                            export_cli_drv,
                            export_cli_path,
                            fixture["restricted"]["path"],
                            fixture["child"]["path"],
                        ])
                        == set()
                    )

                    stage3_state = work / "stage3-finalize-state"
                    stage3_state.mkdir()
                    shutil.copyfile(stage1_state / "manifest.json", stage3_state / "manifest.json")
                    run([
                        sys.executable,
                        "-B",
                        str(ROOT / "infra/ci"),
                        "prepare-exports",
                        "--state",
                        str(stage3_state),
                        "--project-dir",
                        str(prepares_project),
                    ])
                    assert valid_paths([export_oci_path, export_cli_path]) == {
                        export_oci_path,
                        export_cli_path,
                    }
                    assert (stage3_state / "jobs/export-oci").resolve() == Path(
                        export_oci_path
                    ).resolve()
                    assert (stage3_state / "jobs/export-cli").resolve() == Path(
                        export_cli_path
                    ).resolve()
                    # Cached FOSS `export-cli` was substituted directly via `--max-jobs 0` without instantiating
                    # its .drv, whereas excluded `export-oci` was instantiated and built on demand!
                    assert valid_paths([export_cli_drv]) == set()
                    assert valid_paths([export_oci_drv]) == {export_oci_drv}

                    # Explicit `nix-ci instantiate --exports` instantiates the remaining `export-cli` .drv.
                    run([
                        sys.executable,
                        "-B",
                        str(ROOT / "infra/ci"),
                        "instantiate",
                        "--state",
                        str(stage3_state),
                        "--exports",
                    ])
                    assert valid_paths([export_oci_drv, export_cli_drv]) == {
                        export_oci_drv,
                        export_cli_drv,
                    }

                    # Minimal manifest containing only `exportTargets` still links `<state>/jobs/<name>`.
                    minimal_export_state = work / "minimal-export-links"
                    minimal_export_state.mkdir()
                    (minimal_export_state / "manifest.json").write_text(
                        json.dumps({
                            "groups": [],
                            "exportTargets": stage1_manifest["exportTargets"],
                        })
                    )
                    build.link_job_outputs(minimal_export_state)
                    assert (minimal_export_state / "jobs/export-oci").resolve() == Path(
                        export_oci_path
                    ).resolve()
                    assert (minimal_export_state / "jobs/export-cli").resolve() == Path(
                        export_cli_path
                    ).resolve()

                    # Before merge_timings, Stage 1 verify_results must fail because uncached VMs are missing!
                    try:
                        report.verify_results(stage1_state)
                    except RuntimeError as err:
                        assert "uncached-vm" in str(err) and "untrusted-vm" in str(err), err
                    else:
                        raise AssertionError("verify_results passed before merging Stage 2 VM timings")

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
                    builder_errors, waiter_errors = [], []

                    def _run_primary():
                        try:
                            run_build([concurrent_entry], state=state_builder, phase="concurrent")
                        except BaseException as exc:
                            builder_errors.append(exc)

                    def _run_waiter():
                        try:
                            run_build([concurrent_entry], state=state_waiter, phase="concurrent")
                        except BaseException as exc:
                            waiter_errors.append(exc)

                    primary_thread = threading.Thread(target=_run_primary)
                    waiter_thread = threading.Thread(target=_run_waiter)
                    try:
                        primary_thread.start()
                        assert conc_entered.wait(60), "primary build did not reach gate"
                        waiter_thread.start()
                        waiter_deadline = time.monotonic() + 60
                        while not list(state_waiter.glob("nix-events-*.jsonl")):
                            assert not waiter_errors, waiter_errors
                            assert time.monotonic() < waiter_deadline, "waiter build did not initialize"
                            time.sleep(0.05)
                    finally:
                        conc_release.set()
                    primary_thread.join(timeout=30)
                    waiter_thread.join(timeout=30)
                assert not builder_errors, builder_errors
                assert not waiter_errors, waiter_errors
                primary_target = [
                    e for e in read_records(state_builder / "timings.jsonl") if e["kind"] == "target"
                ][-1]
                waiter_target = [
                    e for e in read_records(state_waiter / "timings.jsonl") if e["kind"] == "target"
                ][-1]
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
                    ["nix-store", "--delete", *candidates],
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
