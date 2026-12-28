"""Run a foreground, read-only HTTPS share backed by Nginx and Dufs in gVisor."""

import argparse
import base64
from contextlib import contextmanager, suppress
import csv
import fcntl
import fnmatch
import glob
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote


PROFILE_TYPE = "application/x-apple-aspen-config"
RUNTIME = Path("/run/site-httpserver")
INTERRUPTS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def nginx_quote(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def mounts(mountinfo=Path("/proc/self/mountinfo")):
    def unescape(value):
        return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)
    entries = []
    for line in reversed(mountinfo.read_text().splitlines()):
        fields = line.split()
        entries.append((Path(unescape(fields[4])), fields[2], Path(unescape(fields[3]))))
    return sorted(entries, key=lambda entry: len(entry[0].parts), reverse=True)


def safe_resolve(path):
    try:
        return path.resolve()
    except PermissionError:
        if path.parent == path:
            return path
        return safe_resolve(path.parent) / path.name


def backing_path(path, entries):
    # realpath alone cannot resolve an impermanence bind mount to /persist.
    for mount, device, root in entries:
        if path.is_relative_to(mount):
            return device, root / path.relative_to(mount)
    raise ValueError(f"Cannot identify filesystem for {path}")


def reject_symlink(path):
    if path.is_symlink():
        raise ValueError(f"Symbolic links are not supported in temporary shares: {path}")


def blocked_name(name, settings):
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in settings["blockedNames"])


def scan_directory(source, settings):
    def fail(error):
        raise error

    for directory, dirs, files in os.walk(source, onerror=fail, followlinks=False):
        parent = Path(directory)
        for name in dirs + files:
            path = parent / name
            reject_symlink(path)
            if blocked_name(name, settings):
                yield path.relative_to(source).as_posix()


def selection(raw, settings):
    if any("," in item for item in settings["blockedNames"]):
        raise ValueError("blockedNames entries must not contain commas")
    lexical = Path(os.path.abspath(os.path.expanduser(raw)))
    reject_symlink(lexical)
    source = lexical.resolve(strict=True)
    if not source.is_file() and not source.is_dir():
        raise ValueError("The source must be a regular file or directory")
    if any(ord(c) < 32 for c in str(source)):
        raise ValueError("The source path contains control characters")
    entries = mounts()
    device, physical = backing_path(source, entries)
    for name in settings["blockedNames"]:
        if any(fnmatch.fnmatchcase(part, name) for p in (lexical, source, physical) for part in p.parts):
            raise ValueError(f"The source is inside a blocked name: {name}")
    broad = ["/", "/home", "/etc", "/run", "/var", "/nix", settings["home"], settings["persistRoot"]]
    for path in broad:
        if (device, physical) == backing_path(Path(path).resolve(), entries):
            raise ValueError("Choose a specific file or directory within this root")
    denied = []
    for path in settings["blockedPaths"]:
        blocked = safe_resolve(Path(os.path.abspath(os.path.expanduser(path))))
        blocked_device, blocked_physical = backing_path(blocked, entries)
        if device != blocked_device:
            continue
        if physical.is_relative_to(blocked_physical):
            raise ValueError(f"The source is inside a blocked path: {path}")
        if blocked_physical.is_relative_to(physical):
            denied.append(blocked_physical.relative_to(physical).as_posix())
    if source.is_dir():
        denied.extend(scan_directory(source, settings))
    return source, denied


def login_page(settings, source, grouped_code):
    profile_url = "/" + quote(source.name, safe="") if source.is_file() and source.suffix.lower() == ".mobileconfig" else ""
    return (Path(settings["loginPage"]).read_text()
            .replace("@PROFILE_URL@", profile_url)
            .replace("@GROUPED_CODE@", "true" if grouped_code else "false"))


def single_mime_hints(source):
    if not source.is_file():
        return "", ""
    suffix = source.suffix.lower()
    if suffix == ".mobileconfig":
        return PROFILE_TYPE, ""
    if suffix in (".mjs", ".cjs"):
        return "text/javascript; charset=utf-8", ""
    if suffix in (".tsx", ".jsx", ".mts", ".cts"):
        return "text/plain; charset=utf-8", ""
    if not suffix:
        result = subprocess.run(
            ["file", "--brief", "--mime-type", "--", str(source)],
            check=False, capture_output=True, text=True,
        )
        detected = result.stdout.strip() if result.returncode == 0 else ""
        if (detected and detected not in ("application/octet-stream", "inode/x-empty")
                and not detected.startswith("text/")):
            return "", detected
    return "", ""


def dufs_arguments(settings, denied, source, mode):
    args = ["--bind", "/tmp/dufs.sock", "--log-format", ""]
    if source.is_dir():
        args.extend(["--allow-search", "--allow-archive", "--allow-hash"])
        # Dufs splits basename globs on commas, so a literal comma needs a wildcard.
        basenames = {glob.escape(Path(path).name).replace(",", "?") for path in denied}
        hidden = [*settings["blockedNames"], *sorted(basenames)]
        if hidden:
            args.extend(["--hidden", ",".join(hidden)])
        if mode == "spa":
            args.append("--render-spa")
        elif mode != "browse":
            args.append("--render-try-index")
        args.append("/share")
    else:
        args.append(f"/single/{source.name}")
    return args


def configuration(settings, denied, source, code, session, grouped_code):
    single_override, magic_fallback = single_mime_hints(source)
    magic_rule = (f'"application/octet-stream" {nginx_quote(magic_fallback)};'
                  if magic_fallback else "")
    auth_maps = auth_locations = guard = cors_preflight = ""
    if code is not None:
        allowed_methods = "GET PROPFIND"
        page = login_page(settings, source, grouped_code)
        script = re.search(r"<script>(.*?)</script>", page, re.S)[1]
        digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
        auth_maps = f"""
    map $http_x_share_session $share_authorized {{
        default 0;
        ~^{session}$ 1;
    }}
    map $http_x_share_code $login_file {{
        default /denied;
        ~^{code.encode().hex()}$ /accepted;
    }}
    map $login_file $login_cookie {{
        default "";
        /accepted "site_share={session}; Path=/; Secure; HttpOnly; SameSite=Lax";
    }}
    # Without HAProxy's masked key, IPv6 clients share a single limit.
    map $http_x_forwarded_for $login_fallback {{
        default unknown;
        ~^[0-9.]+$ $http_x_forwarded_for;
    }}
    map $http_x_real_client_key $login_limit_key {{
        default $http_x_real_client_key;
        "" $login_fallback;
    }}
    limit_req_zone $login_limit_key zone=login:1m rate=1r/s;
"""
        guard = 'if ($share_authorized = 0) { return 401; }'
        auth_locations = f"""
        error_page 401 =200 @login;
        location @login {{
            root /login;
            add_header X-Content-Type-Options nosniff always;
            add_header Cache-Control "no-store" always;
            add_header Content-Security-Policy "default-src 'none'; script-src 'sha256-{digest}'; style-src 'unsafe-inline'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'" always;
            try_files /index.html =404;
        }}
        location = /_share/login {{
            limit_except POST {{ deny all; }}
            limit_req zone=login burst=5 nodelay;
            limit_req_status 429;
            root /login;
            default_type text/plain;
            # A valid static target rejects POST after access/limit checks.
            error_page 405 = @accepted;
            try_files $login_file =403;
        }}
        location @accepted {{
            add_header Set-Cookie $login_cookie;
            add_header Cache-Control "no-store" always;
            return 204;
        }}
"""
        response_headers = """
            proxy_hide_header Content-Type;
            proxy_hide_header Cache-Control;
            add_header Content-Type $final_content_type always;
            add_header Cache-Control "no-store" always;"""
    else:
        allowed_methods = "GET OPTIONS PROPFIND"
        cors_preflight = """
            if ($request_method = OPTIONS) {
                add_header Access-Control-Allow-Origin "*" always;
                add_header Access-Control-Allow-Methods "GET, HEAD, OPTIONS, PROPFIND" always;
                add_header Access-Control-Allow-Headers "Range, If-None-Match, If-Modified-Since, Content-Type, Depth" always;
                add_header Access-Control-Max-Age "86400" always;
                return 204;
            }"""
        response_headers = """
            proxy_hide_header Content-Type;
            add_header Content-Type $final_content_type always;
            add_header Access-Control-Allow-Origin "*" always;
            add_header Access-Control-Allow-Methods "GET, HEAD, OPTIONS, PROPFIND" always;
            add_header Access-Control-Expose-Headers "Content-Length, Content-Range, Accept-Ranges, ETag, Last-Modified" always;"""
    names = [fnmatch.translate(name).removesuffix(r"\z").removesuffix(r"\Z")
             for name in settings["blockedNames"]]
    patterns = [f"(?:^|/)(?:{'|'.join(names)})(?:/|$)"] if names else []
    patterns.extend(f"^/{re.escape(path)}(?:/|$)" for path in denied)
    rules = [f"location ~ {nginx_quote(pattern)} {{ {guard} return 404; }}" for pattern in patterns]
    return f"""
worker_processes 1;
pid /tmp/nginx.pid;
error_log /dev/stderr warn;
events {{ worker_connections 128; }}
http {{
    log_format files escape=json
        '{{"time":"$time_iso8601","port":{settings["port"]},"client":"$http_x_forwarded_for",'
        '"method":"$request_method","url":"$request_uri","path":"$uri","status":$status,'
        '"request_bytes":$request_length,"response_bytes":$bytes_sent,"seconds":$request_time}}';
    access_log /dev/stdout files;
    include /etc/nginx/mime.types;
    default_type application/octet-stream;
    client_body_temp_path /tmp/body;
    proxy_temp_path /tmp/proxy;
    fastcgi_temp_path /tmp/fcgi;
    uwsgi_temp_path /tmp/uwsgi;
    scgi_temp_path /tmp/scgi;

    gzip on;
    gzip_comp_level 4;
    gzip_min_length 1024;
    gzip_types text/plain text/css text/javascript application/javascript application/json application/manifest+json application/wasm text/markdown text/xml application/xml image/svg+xml text/csv;

    map $uri $override_content_type {{
        default {nginx_quote(single_override)};
        ~*\\.mobileconfig$ "{PROFILE_TYPE}";
        ~*\\.(?:mjs|cjs)$ "text/javascript; charset=utf-8";
        ~*\\.(?:tsx|jsx|mts|cts)$ "text/plain; charset=utf-8";
    }}
    map $upstream_http_content_type $normalized_upstream_type {{
        default $upstream_http_content_type;
        "video/vnd.dlna.mpeg-tts; charset=UTF-8" "text/plain; charset=utf-8";
        "application/rls-services+xml; charset=UTF-8" "text/plain; charset=utf-8";
        {magic_rule}
    }}
    map $override_content_type $final_content_type {{
        "" $normalized_upstream_type;
        default $override_content_type;
    }}
    {auth_maps}
    server {{
        listen unix:/socket/backend.sock;
        server_name _;
        absolute_redirect off;
        {auth_locations}
        {"\n        ".join(rules)}
        location ~ ^/__dufs_[^/]+__/index\\.js$ {{
            {guard}
            {cors_preflight}
            limit_except {allowed_methods} {{ deny all; }}
            proxy_http_version 1.1;
            proxy_set_header Connection "";
            proxy_set_header Host $http_host;
            proxy_set_header X-Share-Session "";
            proxy_set_header Accept-Encoding "";
            sub_filter '`target="_blank"`' '""';
            sub_filter_once on;
            sub_filter_types *;
            {response_headers}
            proxy_pass http://unix:/tmp/dufs.sock;
        }}
        location / {{
            {guard}
            {cors_preflight}
            limit_except {allowed_methods} {{ deny all; }}
            proxy_http_version 1.1;
            proxy_set_header Connection "";
            proxy_set_header Host $http_host;
            proxy_set_header X-Share-Session "";
            proxy_buffering off;
            {response_headers}
            proxy_pass http://unix:/tmp/dufs.sock;
        }}
    }}
}}
"""


def lan_addresses():
    links = json.loads(subprocess.check_output(["ip", "-j", "-d", "link", "show"]))
    by_name = {link["ifname"]: link for link in links}
    by_index = {link["ifindex"]: link for link in links}

    def physical(link, visited):
        name = link["ifname"]
        if name in visited:
            return False
        if Path(f"/sys/class/net/{name}/device").exists():
            return True
        kind = link.get("linkinfo", {}).get("info_kind")
        visited = visited | {name}
        if kind == "vlan":
            parent = by_index.get(link.get("link_index")) or by_name.get(link.get("link"))
            return parent is not None and physical(parent, visited)
        if kind in ("bridge", "bond"):
            return any(physical(member, visited) for member in links
                       if member.get("master") in (name, link["ifindex"]))
        return False

    addresses = []
    for interface in json.loads(subprocess.check_output(["ip", "-j", "address", "show", "up"])):
        link = by_name.get(interface["ifname"])
        if not link or link.get("operstate") not in ("UP", "UNKNOWN") or not physical(link, set()):
            continue
        for item in interface.get("addr_info", []):
            address = ipaddress.ip_address(item["local"])
            if item["scope"] != "global" or item.get("tentative") or item.get("deprecated"):
                continue
            if not address.is_loopback and not address.is_link_local:
                addresses.append((interface["ifname"], str(address)))
    return sorted(set(addresses))


def certificate_description(label, der):
    details = subprocess.check_output(
        ["openssl", "x509", "-inform", "DER", "-noout", "-subject", "-enddate"], input=der).decode().strip()
    digest = hashlib.sha256(der).hexdigest().upper()
    print(f"{label}\n{details}\nSHA-256: {':'.join(digest[i:i + 2] for i in range(0, len(digest), 2))}", flush=True)


def describe_share(source, settings, code):
    ca_file = Path("/var/lib/site-files/ca.crt")
    context = ssl.create_default_context(cafile=ca_file)
    # Inspect the certificate actually served by 8444, independently of its SAN.
    context.check_hostname = False
    with socket.create_connection(("127.0.0.1", settings["port"]), timeout=10) as connection:
        with context.wrap_socket(connection, server_hostname="localhost") as tls:
            der = tls.getpeercert(binary_form=True)
            names = tls.getpeercert().get("subjectAltName", ())
    print(f"Sharing {source}", flush=True)
    certificate_description("8444 server certificate — compare in the browser before entering the code:", der)
    certificate_description("Server CA — trust when installing:", ssl.PEM_cert_to_DER_cert(ca_file.read_text()))
    addresses = lan_addresses()
    if not addresses:
        print("No active LAN interface address; showing localhost.", file=sys.stderr)
        addresses = [("local", "localhost")]
    for interface, address in addresses:
        covered = ("DNS", address) in names if address == "localhost" else any(
            kind == "IP Address" and ipaddress.ip_address(value) == ipaddress.ip_address(address)
            for kind, value in names)
        host = f"[{address}]" if ":" in address else address
        url = f"https://{host}:{settings['port']}/"
        print(f"\n{interface}: {url}", flush=True)
        if not covered:
            print(f"SAN missing: {address}. Add it to files.certificateNames in SOPS, deploy, then run sudo site-files-certificate.", file=sys.stderr)
        subprocess.run(["qrencode", "--type=ANSIUTF8", "--", url], check=True)
    if code is not None:
        print(f"\nAccess code: {code}", flush=True)


def mount_argument(source, destination, readonly=True, recursive=False):
    out = io.StringIO()
    fields = ["type=bind", f"source={source}", f"destination={destination}"]
    if readonly:
        fields.append("readonly")
    if not recursive:
        fields.append("bind-recursive=disabled")
    csv.writer(out, lineterminator="").writerow(fields)
    return out.getvalue()


def directory_mounts(source, denied, work):
    args = ["--mount", mount_argument(source, "/share")]
    masks = work / "masks"
    masks.mkdir()
    masked = set()
    for index, rel in enumerate(sorted(set(denied))):
        path = source / rel
        if any(parent in masked for parent in path.parents):
            continue
        try:
            mode = path.lstat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            continue
        mask = masks / str(index)
        if stat.S_ISDIR(mode):
            mask.mkdir()
            mask.chmod(0o555)
            masked.add(path)
        elif stat.S_ISREG(mode):
            mask.touch()
            mask.chmod(0o444)
        else:
            raise ValueError(f"Cannot mask this file type: {path}")
        args.extend(["--mount", mount_argument(mask, f"/share/{rel}")])
    return args


@contextmanager
def defer_interrupts():
    pending = False

    def interrupt(signum, frame):
        nonlocal pending
        pending = True

    previous = {sig: signal.signal(sig, interrupt) for sig in INTERRUPTS}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if pending:
        raise KeyboardInterrupt


def stop_container(process, name, cidfile):
    try:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=5)
    finally:
        targets = [name]
        if cidfile.exists():
            cid = cidfile.read_text().strip()
            if cid and cid != name:
                targets.append(cid)
        subprocess.run(["docker", "rm", "--force", *targets], timeout=15, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def share(source, denied, settings, code, grouped_code, mode):
    with (RUNTIME / "lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("A temporary share is already running on this host") from None
        if subprocess.run(["docker", "image", "inspect", settings["image"]],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
            subprocess.run(["docker", "load", "--input", settings["imageFile"]], check=True)
        with tempfile.TemporaryDirectory(prefix="share-", dir=RUNTIME) as directory:
            work = Path(directory)
            # Nginx and Dufs apply the name globs at every level.
            paths = sorted({rel for rel in denied if not blocked_name(Path(rel).name, settings)})
            config = work / "nginx.conf"
            session = secrets.token_hex(32)
            config.write_text(configuration(settings, paths, source, code, session, grouped_code))
            config.chmod(0o600)
            login = work / "login"
            login.mkdir()
            (login / "index.html").write_text(login_page(settings, source, grouped_code))
            (login / "accepted").touch()
            cidfile = work / "container-id"
            container_name = f"site-httpserver-{secrets.token_hex(8)}"
            socket_directory = RUNTIME / "socket"
            socket_path = socket_directory / "backend.sock"
            socket_path.unlink(missing_ok=True)
            if source.is_dir():
                source_mounts = directory_mounts(source, denied, work)
            else:
                single_dir = work / "single"
                single_dir.mkdir(mode=0o755)
                (single_dir / source.name).touch()
                source_mounts = [
                    "--mount", mount_argument(single_dir, "/single"),
                    "--mount", mount_argument(source, f"/single/{source.name}"),
                ]
            command = [
                "docker", "run", "--name", container_name, "--cidfile", str(cidfile),
                "--runtime=runsc-files", "--network=none", "--read-only",
                "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--memory=512m", "--memory-swap=512m", "--pids-limit=128",
                "--user", f"{os.getuid()}:{os.getgid()}",
                "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=32m,mode=1777",
                *source_mounts,
                "--mount", mount_argument(config, "/etc/nginx/nginx.conf"),
                "--mount", mount_argument(login, "/login"),
                "--mount", mount_argument(socket_directory, "/socket", readonly=False),
            ]
            for group in os.getgroups():
                command.extend(["--group-add", str(group)])
            command.append(settings["image"])
            command.extend(dufs_arguments(settings, paths, source, mode))
            process = None
            try:
                with defer_interrupts():
                    process = subprocess.Popen(command, start_new_session=True)
                request = f"HEAD / HTTP/1.0\r\nHost: localhost\r\nX-Share-Session: {session}\r\n\r\n".encode()
                deadline = time.monotonic() + 30
                while (remaining := deadline - time.monotonic()) > 0:
                    if process.poll() is not None:
                        raise RuntimeError("The sharing container failed to start")
                    with suppress(OSError), socket.socket(socket.AF_UNIX) as probe:
                        probe.settimeout(min(1, remaining))
                        probe.connect(str(socket_path))
                        probe.sendall(request)
                        with probe.makefile("rb") as response:
                            if re.match(rb"HTTP/1\.[01] [234]\d\d ", response.readline(256)):
                                break
                    time.sleep(0.1)
                else:
                    raise RuntimeError("The sharing socket was not ready within 30 seconds")
                describe_share(source, settings, code)
                print("Press Ctrl+C to stop sharing.", file=sys.stderr)
                if process.wait() != 0:
                    raise RuntimeError("The sharing container stopped unexpectedly")
            finally:
                with defer_interrupts():
                    try:
                        stop_container(process, container_name, cidfile)
                    finally:
                        socket_path.unlink(missing_ok=True)


def main():
    settings = json.loads(Path(sys.argv[1]).read_text())
    parser = argparse.ArgumentParser(prog="httpserver", description=__doc__)
    parser.add_argument("source", nargs="?", default=".", help="file or directory (default: current directory)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--spa", action="store_const", dest="mode", const="spa",
                      help="serve single-page application routes through index.html")
    mode.add_argument("--browse", action="store_const", dest="mode", const="browse",
                      help="open the file browser even when index.html is present")
    access = parser.add_mutually_exclusive_group()
    access.add_argument("--code", help="require this access code for the current share")
    access.add_argument("--random-code", action="store_true", help="generate a 12-character access code displayed as XXXX-XXXX-XXXX")
    args = parser.parse_args(sys.argv[2:])
    code = args.code
    if args.random_code:
        raw = "".join(secrets.choice("23456789ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(12))
        code = "-".join(raw[start:start + 4] for start in range(0, 12, 4))
    if code is not None and (not code or len(code.encode()) > 256 or any(ord(c) < 32 for c in code)):
        parser.error("Use a nonempty access code, at most 256 UTF-8 bytes, without control characters")
    if os.getuid() != pwd.getpwnam(settings["user"]).pw_uid:
        parser.error(f"Run as {settings['user']}, the configured sharing user")
    try:
        source, denied = selection(args.source, settings)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    if args.mode and not source.is_dir():
        parser.error(f"--{args.mode} requires a directory")
    def interrupted(signum, frame):
        raise KeyboardInterrupt
    for sig in INTERRUPTS:
        signal.signal(sig, interrupted)
    try:
        share(source, denied, settings, code, args.random_code, args.mode)
    except KeyboardInterrupt:
        return 0
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"httpserver: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
