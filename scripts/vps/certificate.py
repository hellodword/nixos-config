#!/usr/bin/env python3
"""Fetch and validate a certificate bundle before publishing its atomic pair."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request


def check(*args):
    return subprocess.run(["openssl", *args], check=True, capture_output=True, timeout=15).stdout


def https_opener(ca_file):
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(ca_file))))
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    return opener


def regular_file(path):
    return not path.is_symlink() and path.is_file()


def intact_bundle(directory):
    return directory.is_dir() and regular_file(directory / "tls.crt") and regular_file(directory / "tls.key")


def replace_symlink(link, target):
    next_link = link.with_name(f".{link.name}-next")
    next_link.unlink(missing_ok=True)
    next_link.symlink_to(target)
    os.replace(next_link, link)


def mark_changed(state):
    fd = os.open(state / "changed", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.utime(fd)
    finally:
        os.close(fd)


def refresh(request_file, state, ca_file):
    settings = json.loads(request_file.read_text())
    url = settings["url"]
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("certificate endpoint must use https://")
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": "Bearer " + settings["token"],
            "User-Agent": "site-vps-certificate",
        },
    )
    with https_opener(ca_file).open(request, timeout=30) as response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("certificate response exceeds 1 MiB")
    bundle = json.loads(raw)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    current = state / "current"
    with (state / ".lock").open("a") as lock, tempfile.TemporaryDirectory(prefix=".candidate-", dir=state) as temp:
        candidate = Path(temp)
        cert, key = candidate / "tls.crt", candidate / "tls.key"
        cert.write_text(bundle["certificate"])
        key.write_text(bundle["key"])
        cert.chmod(0o600)
        key.chmod(0o600)
        for name in settings.get("names", [settings["serverName"]]):
            check("verify", "-CAfile", str(ca_file), "-untrusted", str(cert), "-verify_hostname", name, str(cert))
        if check("x509", "-in", str(cert), "-pubkey", "-noout") != check("pkey", "-in", str(key), "-pubout"):
            raise ValueError("certificate and private key do not match")
        identity = hashlib.sha256(cert.read_bytes() + key.read_bytes()).hexdigest()
        destination = state / identity
        fcntl.flock(lock, fcntl.LOCK_EX)
        checkend = "604800" if current.is_symlink() and intact_bundle(current) else "0"
        check("x509", "-in", str(cert), "-checkend", checkend, "-noout")
        destination_intact = not destination.is_symlink() and intact_bundle(destination)
        old_target = current.readlink() if current.is_symlink() else None
        if old_target == Path(identity) and destination_intact:
            return False
        pending = state / "pending"
        replace_symlink(pending, identity)
        if not destination_intact:
            staged = Path(tempfile.mkdtemp(prefix=".stage-", dir=state))
            try:
                staged.chmod(0o700)
                shutil.copy2(cert, staged / "tls.crt")
                shutil.copy2(key, staged / "tls.key")
                mark_changed(state)
                if destination.is_symlink() or not destination.is_dir():
                    destination.unlink(missing_ok=True)
                elif destination.exists():
                    shutil.rmtree(destination)
                os.replace(staged, destination)
            except BaseException:
                shutil.rmtree(staged, ignore_errors=True)
                raise
        else:
            mark_changed(state)
        if (
            old_target is not None
            and not old_target.is_absolute()
            and len(old_target.parts) == 1
            and old_target.name not in {".", "..", identity}
        ):
            replace_symlink(state / "previous", old_target)
        replace_symlink(current, identity)
        pending.unlink(missing_ok=True)
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--ca-file", required=True, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    args.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        changed = refresh(args.request, args.state, args.ca_file)
    except urllib.error.HTTPError as error:
        error.close()
        parser.exit(1, f"Certificate fetch failed with HTTP {error.code}; the installed bundle remains available.\n")
    except urllib.error.URLError as error:
        parser.exit(1, f"Certificate fetch failed ({error.reason}); the installed bundle remains available.\n")
    except subprocess.CalledProcessError as error:
        lines = error.stderr.decode("utf-8", errors="replace").strip().splitlines()
        detail = lines[-1] if lines else f"openssl exited {error.returncode}"
        parser.exit(1, f"Certificate validation failed ({detail}); the installed bundle remains available.\n")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Certificate refresh failed ({error}); the installed bundle remains available.\n")
    print("Certificate installed" if changed else "Certificate current")


if __name__ == "__main__":
    main()
