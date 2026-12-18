#!/usr/bin/env python3
"""Validate native WM configuration, simplified Chinese font selection, and wallpaper state machine."""
import argparse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time

from unittest.mock import patch

from PIL import Image

from tests.upgrade import checks


def run(args, timeout=15, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=timeout, **kwargs).stdout


def check_fonts(output, work):
    report = {"matching": [], "layout": []}
    env = os.environ | {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "XDG_CACHE_HOME": str(work / "font-cache")}
    for language in ("en", "zh-cn", "und"):
        for family in ("sans-serif", "serif", "monospace", "Noto Sans", "Noto Serif"):
            for char in "中骨直令返羽曜":
                matched = run(["fc-match", "--format=%{family}", f"{family}:lang={language}:charset={ord(char):x}"], env=env)
                checks.expect(" SC" in matched, "fonts", (family, language, char, matched))
                report["matching"].append({"language": language, "request": family, "character": char, "font": matched})
    sample = "ABCD|ABCD|\n中文|中文|\n0O 1lI (){}[] => != 简体中文 骨直令返羽曜\n ABCD  中文\n😀 👩🏽‍💻 🇨🇳"
    for size in (16, 20, 24):
        for style in ("Regular", "Bold", "Italic"):
            layout = work / "font-layout.json"
            run(["pango-view", "--no-display", "--pixels", f"--font=monospace {style} {size}",
                 "--language=en", "--text=" + sample, "--serialize-to=" + str(layout)], env=env, timeout=60)
            lines = json.loads(layout.read_text())["output"]["lines"]
            widths = [sum(g["width"] for run in line["runs"] for g in run["glyphs"]) / 1024 for line in lines[:2]]
            checks.expect(widths[0] == widths[1], "layout", (size, style, widths))
            for line in lines:
                for shaped in line["runs"]:
                    encoded = shaped["text"].encode("utf-8")
                    for glyph in shaped["glyphs"]:
                        if glyph["glyph"] & 0x10000000:
                            char = encoded[glyph["log-cluster"]:].decode("utf-8")[0]
                            # Symbol-only fonts have no space glyph; Pango still advances it.
                            checks.expect(char.isspace(), "layout", (char, shaped["font"]))
            report["layout"].append({"size": size, "style": style, "ascii_width": widths[0], "han_width": widths[1]})
    run(["pango-view", "--no-display", "--pixels", "--font=monospace 20", "--language=en",
         "--text=" + sample, "--output=" + str(output / "font-sample.png")], env=env, timeout=60)
    (output / "fonts.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))


def check_wallpaper(output, work, script):
    tls = work / "wallpaper-tls"
    tls.mkdir(mode=0o700)
    run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=Synthetic Wallpaper CA",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        "-keyout", str(tls / "ca.key"), "-out", str(tls / "ca.pem"),
    ])
    run([
        "openssl", "req", "-newkey", "rsa:2048", "-nodes",
        "-subj", "/CN=127.0.0.1",
        "-addext", "basicConstraints=critical,CA:FALSE",
        "-addext", "keyUsage=critical,digitalSignature,keyEncipherment",
        "-addext", "extendedKeyUsage=serverAuth",
        "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost",
        "-keyout", str(tls / "key.pem"), "-out", str(tls / "server.csr"),
    ])
    run([
        "openssl", "x509", "-req", "-in", str(tls / "server.csr"),
        "-CA", str(tls / "ca.pem"), "-CAkey", str(tls / "ca.key"), "-CAcreateserial",
        "-days", "1", "-copy_extensions", "copyall", "-out", str(tls / "cert.pem"),
    ])

    home = work / "wallpaper-home"
    runtime = work / "wallpaper-runtime"
    stubs = work / "wallpaper-stubs"
    for directory in (home, runtime, stubs):
        directory.mkdir(mode=0o700)

    swaymsg_log = work / "swaymsg.jsonl"
    systemctl_log = work / "systemctl.jsonl"
    systemctl_state = work / "systemctl-state.json"

    swaymsg_stub = stubs / "swaymsg"
    swaymsg_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "with pathlib.Path(os.environ['STUB_SWAYMSG_LOG']).open('a') as f:\n"
        "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "print(json.dumps([{'success': True}]))\n"
    )
    swaymsg_stub.chmod(0o755)

    systemctl_stub = stubs / "systemctl"
    systemctl_stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "state_path = pathlib.Path(os.environ['STUB_SYSTEMCTL_STATE'])\n"
        "state = json.loads(state_path.read_text())\n"
        "with pathlib.Path(os.environ['STUB_SYSTEMCTL_LOG']).open('a') as f:\n"
        "    f.write(json.dumps(args) + '\\n')\n"
        "if args == ['--user', 'is-active', '--quiet', 'site-sway.target']:\n"
        "    sys.exit(0 if state['active'] else 3)\n"
        "if args == ['--user', 'list-units', '--all', '--output=json', 'site-wallpaper-fetch@*.timer']:\n"
        "    print(json.dumps([{'unit': u} for u in state['timers']]))\n"
        "    sys.exit(0)\n"
        "if args[:3] == ['--user', '--no-block', 'stop']:\n"
        "    stopped = set(args[3:])\n"
        "    state['timers'] = [u for u in state['timers'] if u not in stopped]\n"
        "    state_path.write_text(json.dumps(state))\n"
        "    sys.exit(0)\n"
        "if args[:3] == ['--user', '--no-block', 'start'] and len(args) == 4:\n"
        "    if args[3] not in state['timers']:\n"
        "        state['timers'].append(args[3])\n"
        "    state_path.write_text(json.dumps(state))\n"
        "    sys.exit(0)\n"
        "sys.exit(f'unexpected systemctl args: {args!r}')\n"
    )
    systemctl_stub.chmod(0o755)

    def make_jpeg(color):
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), color).save(buf, format="JPEG")
        return buf.getvalue()

    images_payload = {
        "/202601010000.jpg": make_jpeg((180, 40, 70)),
        "/202601020000.jpg": make_jpeg((40, 70, 180)),
    }
    default_feed = {
        "images": [
            {"fullstartdate": "202601010000", "url": "/202601010000.jpg"},
            {"fullstartdate": "202601020000", "url": "/202601020000.jpg"},
        ]
    }
    server_state = {
        "status": 200,
        "feed": default_feed,
        "hold_started": threading.Event(),
        "hold_release": threading.Event(),
    }

    class WallpaperServer(BaseHTTPRequestHandler):
        def log_message(self, _fmt, *_args):
            return

        def do_GET(self):
            if self.path.startswith("/HPImageArchive.aspx"):
                if server_state["status"] != 200:
                    self.send_error(server_state["status"], "synthetic upstream failure")
                    return
                body = json.dumps(server_state["feed"]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/held.jpg":
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(192 * 1024))
                    self.end_headers()
                    self.wfile.write(b"x" * (96 * 1024))
                    self.wfile.flush()
                    server_state["hold_started"].set()
                    server_state["hold_release"].wait(timeout=20)
                except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
                    pass
                return
            body = images_payload.get(self.path)
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ssl_ctx.load_cert_chain(certfile=str(tls / "cert.pem"), keyfile=str(tls / "key.pem"))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), WallpaperServer)
    httpd.socket = ssl_ctx.wrap_socket(httpd.socket, server_side=True)
    port = httpd.server_address[1]
    feed_url = f"https://127.0.0.1:{port}/HPImageArchive.aspx?format=js&idx=0&n=8&mkt=en-WW"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        base_env = os.environ | {
            "HOME": str(home),
            "XDG_RUNTIME_DIR": str(runtime),
            "XDG_CURRENT_DESKTOP": "sway:X-Sway",
            "SSL_CERT_FILE": str(tls / "ca.pem"),
            "NIX_SSL_CERT_FILE": str(tls / "ca.pem"),
            "STUB_SWAYMSG_LOG": str(swaymsg_log),
            "STUB_SYSTEMCTL_LOG": str(systemctl_log),
            "STUB_SYSTEMCTL_STATE": str(systemctl_state),
        }
        library = home / "Pictures/wallpaper"
        state_dir = home / ".local/state/site-wallpaper"

        def invoke_wallpaper(action, *, feed=feed_url, check=True):
            cmd = [
                sys.executable, str(script), action,
                "--swaymsg", str(swaymsg_stub),
                "--systemctl", str(systemctl_stub),
                "--feed", feed,
            ]
            return subprocess.run(cmd, env=base_env, check=check, capture_output=True, text=True, timeout=20)

        def read_jsonl(path):
            return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

        def reset_logs():
            swaymsg_log.unlink(missing_ok=True)
            systemctl_log.unlink(missing_ok=True)

        def fetch_state(*additional):
            state = json.loads((state_dir / "fetch.json").read_text())
            assert state["result"] in ("new", "failed", "unchanged", *additional), state
            return state

        def current():
            path = state_dir / "current"
            return Path(path.read_text()) if path.exists() else None

        # Prove the download boundary independently of refresh and presentation.
        spec = importlib.util.spec_from_file_location("wallpaper", script)
        wallpaper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wallpaper)
        wallpaper.LIBRARY = work / "validated"
        with patch.dict(os.environ, base_env):
            validated = wallpaper.collect(feed_url)
            assert sorted(p.name for p in validated) == ["202601010000.jpg", "202601020000.jpg"]
            for image in validated:
                with Image.open(image) as decoded:
                    decoded.load()
                    assert decoded.size == (64, 64)
            server_state["feed"] = {"images": [{"fullstartdate": "202601040000", "url": "/limit.jpg"}]}
            jpeg = images_payload["/202601010000.jpg"]
            for oversized in (True, False):
                images_payload["/limit.jpg"] = jpeg + bytes(32 * 1024 * 1024) if oversized else jpeg
                with patch.object(wallpaper, "time") as clock:
                    clock.monotonic.side_effect = (lambda: 0) if oversized else iter([0, 31])
                    try:
                        wallpaper.collect(feed_url)
                    except ValueError as error:
                        assert "size or time limit" in str(error), error
                    else:
                        raise AssertionError("accepted oversized or late image")
                assert sorted(wallpaper.LIBRARY.iterdir()) == sorted(validated)
            del images_payload["/limit.jpg"]
            server_state["feed"] = default_feed

        # Inactive sessions keep existing timers. Active sessions catch up once.
        systemctl_state.write_text(json.dumps({"active": False, "timers": ["site-wallpaper-fetch@1000.timer"]}))
        reset_logs()
        invoke_wallpaper("schedule")
        checks.expect(read_jsonl(systemctl_log) == [["--user", "is-active", "--quiet", "site-sway.target"]]
                      and json.loads(systemctl_state.read_text())["timers"] == ["site-wallpaper-fetch@1000.timer"],
                      "schedule", "inactive session")

        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for obsolete in (["site-wallpaper-fetch@1000.timer", "site-wallpaper-fetch@2000.timer"],
                         ["site-wallpaper-fetch@1500.timer"]):
            systemctl_state.write_text(json.dumps({"active": True, "timers": obsolete}))
            reset_logs()
            before = time.time()
            invoke_wallpaper("schedule")
            after = time.time()
            timers = json.loads(systemctl_state.read_text())["timers"]
            calls = read_jsonl(systemctl_log)
            if checks.expect(len(timers) == 1, "schedule", timers):
                due = int(timers[0].removeprefix("site-wallpaper-fetch@").removesuffix(".timer"))
                checks.expect(math.ceil(before + 2) <= due <= math.ceil(after + 2) + 1
                              and ["--user", "--no-block", "stop", *obsolete] in calls
                              and calls[-1] == ["--user", "--no-block", "start", timers[0]], "schedule", calls)
            overdue_attempt = datetime.fromtimestamp(time.time() - 7200, timezone.utc).isoformat()
            (state_dir / "fetch.json").write_text(json.dumps({"lastAttempt": overdue_attempt, "result": "unchanged"}))

        recent_ts = time.time() - 600
        recent_attempt = datetime.fromtimestamp(recent_ts, timezone.utc).isoformat()
        expected_future_due = math.ceil(datetime.fromisoformat(recent_attempt).timestamp() + 3600)
        expected_timer = f"site-wallpaper-fetch@{expected_future_due}.timer"
        (state_dir / "fetch.json").write_text(json.dumps({"lastAttempt": recent_attempt, "result": "new"}))
        reset_logs()
        invoke_wallpaper("schedule")
        scheduled = json.loads(systemctl_state.read_text())["timers"]
        checks.expect(scheduled == [expected_timer], "schedule")
        reset_logs()
        invoke_wallpaper("schedule")
        checks.expect(not any(call[:3] == ["--user", "--no-block", "stop"] for call in read_jsonl(systemctl_log)), "schedule")

        # 2. fetch: new -> unchanged -> failed -> interrupted + input validation rejections.
        (state_dir / "fetch.json").unlink()
        reset_logs()
        first_fetch = invoke_wallpaper("fetch")
        fetched_state = fetch_state()
        newest = library / "202601020000.jpg"
        oldest = library / "202601010000.jpg"
        checks.expect(fetched_state["result"] == "new" and "lastSuccess" in fetched_state
                      and "lastAttempt" in fetched_state, "fetch", (fetched_state, first_fetch.stderr))
        for image in validated:
            target = library / image.name
            if not checks.expect(target.exists(), "fetch", image.name):
                library.mkdir(parents=True, exist_ok=True)
                target.write_bytes(image.read_bytes())
            with Image.open(target) as decoded:
                decoded.load()
                assert decoded.size == (64, 64)
        if not checks.expect(current() == newest and read_jsonl(swaymsg_log) == [
                [f"output * bg {json.dumps(str(newest))} fill"]], "display", "initial wallpaper"):
            (state_dir / "current").write_text(str(newest))

        def snapshots():
            return {p.name: (p.stat().st_ino, p.stat().st_mtime_ns) for p in library.glob("*.jpg")}

        previous = snapshots()
        reset_logs()
        invoke_wallpaper("fetch")
        unchanged_state = fetch_state()
        last_good_success = unchanged_state.get("lastSuccess")
        checks.expect(unchanged_state["result"] == "unchanged" and snapshots() == previous
                      and last_good_success is not None and last_good_success >= fetched_state.get("lastSuccess", ""),
                      "fetch", unchanged_state)
        checks.expect(read_jsonl(swaymsg_log) == [] and current() == newest, "display", "unchanged wallpaper")

        server_state["status"] = 503
        reset_logs()
        invoke_wallpaper("fetch")
        failed_state = fetch_state()
        checks.expect(failed_state["result"] == "failed" and failed_state.get("lastSuccess") == last_good_success,
                      "fetch", failed_state)
        checks.expect(current() == newest and read_jsonl(swaymsg_log) == [], "display", "failed refresh")
        server_state["status"] = 200

        with socket.socket() as closed_sock:
            closed_sock.bind(("127.0.0.1", 0))
            closed_port = closed_sock.getsockname()[1]
            invoke_wallpaper("fetch", feed=f"https://127.0.0.1:{closed_port}/HPImageArchive.aspx")
        unreachable_state = fetch_state()
        checks.expect(unreachable_state["result"] == "failed", "fetch", unreachable_state)
        checks.expect(current() == newest, "display", "unreachable upstream")

        server_state["feed"] = {"images": [{"fullstartdate": "202601030000", "url": "/held.jpg"}]}
        server_state["hold_started"].clear()
        server_state["hold_release"].clear()
        cmd = [
            sys.executable, str(script), "fetch",
            "--swaymsg", str(swaymsg_stub),
            "--systemctl", str(systemctl_stub),
            "--feed", feed_url,
        ]
        with subprocess.Popen(cmd, env=base_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            try:
                assert server_state["hold_started"].wait(timeout=10), "HTTPS download did not reach mid-stream hold"
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    parts = list(library.glob(".bing-*.part"))
                    running = json.loads((state_dir / "fetch.json").read_text()).get("result") == "running"
                    if parts and running:
                        break
                    time.sleep(0.02)
                else:
                    raise AssertionError("Temporary .bing-*.part file or running state was not observed")
                proc.send_signal(signal.SIGTERM)
                _, _ = proc.communicate(timeout=10)
            finally:
                server_state["hold_release"].set()
        assert proc.returncode in (128 + signal.SIGTERM, -signal.SIGTERM), proc.returncode
        interrupted_state = fetch_state("running", "interrupted")
        checks.expect(proc.returncode == 128 + signal.SIGTERM and interrupted_state["result"] == "interrupted"
                      and not list(library.glob(".bing-*.part")) and current() == newest, "interrupted", interrupted_state)
        assert not (library / "202601030000.jpg").exists()

        (state_dir / "current").write_text(str(newest))
        reset_logs()
        valid_files = snapshots()
        images_payload["/bad.jpg"] = b"corrupt-wallpaper-payload"

        http_feed_res = invoke_wallpaper("fetch", feed=f"http://127.0.0.1:{port}/HPImageArchive.aspx")
        http_feed_state = fetch_state()
        assert http_feed_state["result"] == "failed", http_feed_state
        assert "HTTPS" in http_feed_res.stderr, http_feed_res.stderr
        assert (state_dir / "current").read_text() == str(newest)

        for bad_entry, expected_error in (
            ({"fullstartdate": "202601040000", "url": "/bad.jpg"}, "cannot identify image"),
            ({"fullstartdate": "2026-01-04", "url": "/202601010000.jpg"}, "invalid image date"),
            ({"fullstartdate": "202601040000", "url": f"http://127.0.0.1:{port}/202601010000.jpg"}, "HTTPS"),
        ):
            server_state["feed"] = {"images": [bad_entry]}
            res = invoke_wallpaper("fetch")
            rejected_state = fetch_state()
            assert rejected_state["result"] == "failed", rejected_state
            assert expected_error in res.stderr, res.stderr
            assert snapshots() == valid_files
            assert (state_dir / "current").read_text() == str(newest)

        assert not read_jsonl(swaymsg_log)

        # 3. rotate / apply: rotates among valid images while skipping corrupt files.
        corrupt = library / "202601050000.jpg"
        corrupt.write_bytes(b"corrupt-wallpaper-payload")

        reset_logs()
        invoke_wallpaper("apply")
        checks.expect(current() == newest and read_jsonl(swaymsg_log) == [
            [f"output * bg {json.dumps(str(newest))} fill"]], "display", "apply")

        (state_dir / "current").write_text(str(corrupt))
        reset_logs()
        apply_corrupt = invoke_wallpaper("apply")
        assert "Cannot decode wallpaper" in apply_corrupt.stderr, apply_corrupt.stderr
        recovered = current()
        assert all(str(corrupt) not in command for call in read_jsonl(swaymsg_log) for command in call)
        if not checks.expect(recovered in {oldest, newest}, "display", "fallback"):
            recovered = newest
            (state_dir / "current").write_text(str(recovered))

        reset_logs()
        invoke_wallpaper("rotate")
        rotated_once = current()
        checks.expect(rotated_once in {oldest, newest} and rotated_once != recovered, "rotation", rotated_once)
        invoke_wallpaper("rotate")
        checks.expect(current() == recovered, "rotation", current())
        assert all(str(corrupt) not in command for call in read_jsonl(swaymsg_log) for command in call)

        (output / "wallpaper.json").write_text(json.dumps({
            "scheduledTimer": scheduled[0] if len(scheduled) == 1 else None,
            "images": sorted(p.name for p in (oldest, newest)),
            "corruptSkipped": corrupt.name,
        }, indent=2))
    finally:
        httpd.shutdown()
        httpd.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sway-config", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--wallpaper-script", default=Path("scripts/desktop/wallpaper.py"), type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    # UNIX sockets have a 108-byte path limit; a Nix build TMPDIR can be long.
    with tempfile.TemporaryDirectory(prefix="desktop-", dir="/tmp") as temporary:
        work = Path(temporary)
        check_fonts(args.output, work)
        check_wallpaper(args.output, work, args.wallpaper_script)
        env = os.environ | {"XDG_RUNTIME_DIR": str(work)}
        result = subprocess.run(["sway", "--validate", "-d", "-c", str(args.sway_config)], env=env, capture_output=True, text=True, timeout=30)
        (args.output / "sway-validation.log").write_text(result.stdout + result.stderr)
        if result.returncode:
            print(result.stdout + result.stderr, file=sys.stderr)
            result.check_returncode()

if __name__ == "__main__":
    main()
    checks.complete("desktop")
