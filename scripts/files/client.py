"""Issue, install, export and revoke device identities for the file service."""

import argparse
import configparser
import fcntl
import getpass
import hashlib
import os
from pathlib import Path
import plistlib
import pwd
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import traceback
import uuid


STATE = Path("/var/lib/site-files")
AUTHORITY = STATE / "private/clients"
SERVER_CA_NICKNAME = "Private file sharing CA"
DEVICE_CA_NICKNAME = "File service device CA"
CLIENT_NICKNAME_RE = re.compile(r"^site-files \(.+\)$")


def openssl(*args, data=None):
    return subprocess.run(
        ["openssl", *map(str, args)],
        input=data,
        check=True,
        stdout=subprocess.PIPE,
    ).stdout


def fingerprint(cert):
    return hashlib.sha256(openssl("x509", "-in", cert, "-outform", "DER")).hexdigest().upper()


def initialize():
    if AUTHORITY.exists():
        return
    with tempfile.TemporaryDirectory(dir=STATE / "private", prefix="client-ca-") as temporary:
        work = Path(temporary) / "authority"
        work.mkdir()
        (work / "devices").mkdir()
        openssl(
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-noenc",
            "-keyout",
            work / "ca.key",
            "-out",
            work / "ca.crt",
            "-days",
            "7300",
            "-subj",
            f"/CN={DEVICE_CA_NICKNAME}",
            "-addext",
            "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
        )
        (work / "authorized").touch()
        work.rename(AUTHORITY)


def publish():
    devices = sorted((AUTHORITY / "devices").iterdir())
    allowed = [
        fingerprint(device / "certificate.crt")
        for device in devices
        if not (device / "revoked").exists()
    ]
    temporary = AUTHORITY / "authorized.new"
    temporary.write_text("".join(value + "\n" for value in allowed))
    temporary.replace(AUTHORITY / "authorized")
    # A restart closes active TLS connections as well as reloading the allowlist.
    subprocess.run(["systemctl", "try-restart", "site-files-web.service"], check=True)


def issue(name):
    destination = AUTHORITY / "devices" / name
    if destination.exists():
        raise ValueError("This device name already exists; use a new name for a replacement identity")
    with tempfile.TemporaryDirectory(dir=AUTHORITY, prefix="issue-") as temporary:
        work = Path(temporary) / name
        work.mkdir()
        openssl(
            "req",
            "-new",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-noenc",
            "-keyout",
            work / "key.pem",
            "-out",
            work / "request.csr",
            "-subj",
            f"/CN={name}",
        )
        extension = work / "extensions"
        extension.write_text(
            "basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature\n"
            "extendedKeyUsage=clientAuth\n"
            "subjectKeyIdentifier=hash\n"
            "authorityKeyIdentifier=keyid\n"
        )
        openssl(
            "x509",
            "-req",
            "-in",
            work / "request.csr",
            "-CA",
            AUTHORITY / "ca.crt",
            "-CAkey",
            AUTHORITY / "ca.key",
            "-set_serial",
            "0x" + secrets.token_hex(16),
            "-days",
            "3650",
            "-extfile",
            extension,
            "-out",
            work / "certificate.crt",
        )
        (work / "request.csr").unlink()
        extension.unlink()
        work.rename(destination)
    publish()
    print(f"Issued {name}: {fingerprint(destination / 'certificate.crt')}")


def payload(kind, name, **values):
    identifier = str(uuid.uuid4())
    return {
        "PayloadType": kind,
        "PayloadVersion": 1,
        "PayloadUUID": identifier,
        "PayloadIdentifier": "site.files." + identifier,
        "PayloadDisplayName": name,
        **values,
    }


def export(name, output_dir):
    device = AUTHORITY / "devices" / name
    if (device / "revoked").exists():
        raise ValueError("This identity has been revoked; issue a replacement under a new name")
    password = getpass.getpass("PKCS#12 export password: ")
    if not password or "\n" in password or "\r" in password:
        raise ValueError("Use a nonempty, single-line export password")
    if password != getpass.getpass("Repeat password: "):
        raise ValueError("Passwords do not match")
    # Export using OpenSSL 3 modern PKCS#12 defaults (PBES2 AES-256-CBC and
    # HMAC-SHA256); the password is never embedded in the configuration profile.
    identity = openssl(
        "pkcs12",
        "-export",
        "-in",
        device / "certificate.crt",
        "-inkey",
        device / "key.pem",
        "-certfile",
        AUTHORITY / "ca.crt",
        "-name",
        name,
        "-iter",
        "100000",
        "-passout",
        "stdin",
        data=(password + "\n").encode(),
    )
    ca = openssl("x509", "-in", STATE / "ca.crt", "-outform", "DER")
    profile = payload(
        "Configuration",
        f"File service — {name}",
        PayloadContent=[
            payload("com.apple.security.root", "File sharing server CA", PayloadContent=ca),
            payload("com.apple.security.pkcs12", name, PayloadContent=identity),
        ],
    )
    owner = int(os.environ.get("SUDO_UID", "0")), int(os.environ.get("SUDO_GID", "0"))
    output_dir.mkdir(mode=0o700)
    for filename, content in (
        ("server-ca.cer", ca),
        (f"{name}.p12", identity),
        (f"{name}.mobileconfig", plistlib.dumps(profile)),
    ):
        with open(
            os.open(output_dir / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
            "wb",
        ) as handle:
            handle.write(content)
            os.fchown(handle.fileno(), *owner)
    os.chown(output_dir, *owner)
    print(f"Exported {output_dir}")


def write_private_bytes(path, content):
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(6)}.new")
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        handle.write(content)
    temporary.replace(path)


def discover_firefox_profiles(home):
    discovered = []
    seen = set()
    home_resolved = home.resolve()
    for base in (home / ".config/mozilla/firefox", home / ".mozilla/firefox"):
        if not base.is_dir():
            continue
        ini_path = base / "profiles.ini"
        if ini_path.is_file():
            parser = configparser.RawConfigParser(strict=False)
            parser.read(ini_path, encoding="utf-8")
            for section in parser.sections():
                if not section.startswith("Profile") or not parser.has_option(section, "Path"):
                    continue
                raw = parser.get(section, "Path").strip()
                if not raw:
                    continue
                is_rel = parser.get(section, "IsRelative", fallback="1").strip() == "1"
                candidate = (base / raw) if is_rel else Path(raw)
                resolved = candidate.resolve()
                if resolved.is_relative_to(home_resolved) and candidate.is_dir() and resolved not in seen:
                    seen.add(resolved)
                    discovered.append(candidate)
        for name in ("default", "origin", "direct"):
            candidate = base / name
            if candidate.is_dir():
                resolved = candidate.resolve()
                if resolved.is_relative_to(home_resolved) and resolved not in seen:
                    seen.add(resolved)
                    discovered.append(candidate)
    return discovered


def list_nss_nicknames(db_spec):
    output = subprocess.check_output(["certutil", "-L", "-d", db_spec], text=True)
    nicknames = []
    for line in output.splitlines():
        stripped = line.strip()
        if (
            not stripped
            or stripped.startswith("Certificate Nickname")
            or stripped.startswith("SSL,S/MIME")
        ):
            continue
        parts = re.split(r"\s{2,}", stripped)
        if len(parts) >= 2:
            nicknames.append(parts[0])
    return nicknames


def update_nss_database(db_dir, ca_file, p12_file, empty_file, password_file):
    db_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    db_spec = f"sql:{db_dir}"
    if not (db_dir / "cert9.db").exists():
        subprocess.run(
            ["certutil", "-N", "-d", db_spec, "--empty-password"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
    for nickname in list_nss_nicknames(db_spec):
        if CLIENT_NICKNAME_RE.fullmatch(nickname):
            subprocess.run(
                ["certutil", "-F", "-d", db_spec, "-n", nickname, "-f", str(empty_file)],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    for nickname in list_nss_nicknames(db_spec):
        if nickname in (SERVER_CA_NICKNAME, DEVICE_CA_NICKNAME) or CLIENT_NICKNAME_RE.fullmatch(nickname):
            subprocess.run(
                ["certutil", "-D", "-d", db_spec, "-n", nickname],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    subprocess.run(
        ["certutil", "-A", "-d", db_spec, "-n", SERVER_CA_NICKNAME, "-t", "CT,,", "-i", str(ca_file)],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            "pk12util",
            "-i",
            str(p12_file),
            "-d",
            db_spec,
            "-k",
            str(empty_file),
            "-w",
            str(password_file),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )


def install_as_user(home, server_ca, client_bundle, client_key, p12_bytes, p12_password):
    cli_dir = home / ".config/site-files"
    cli_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    cli_dir.chmod(0o700)
    write_private_bytes(cli_dir / "ca.crt", server_ca)
    write_private_bytes(cli_dir / "client.crt", client_bundle)
    write_private_bytes(cli_dir / "client.key", client_key)

    pki_root = home / ".pki"
    pki_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    pki_root.chmod(0o700)
    nss_targets = [pki_root / "nssdb", *discover_firefox_profiles(home)]

    with tempfile.TemporaryDirectory(dir=cli_dir, prefix=".install-") as temporary:
        work = Path(temporary)
        ca_file = work / "ca.crt"
        p12_file = work / "identity.p12"
        empty_file = work / "empty.txt"
        password_file = work / "password.txt"
        write_private_bytes(ca_file, server_ca)
        write_private_bytes(p12_file, p12_bytes)
        write_private_bytes(empty_file, b"\n")
        write_private_bytes(password_file, (p12_password + "\n").encode())
        for target in nss_targets:
            update_nss_database(target, ca_file, p12_file, empty_file, password_file)

    print(f"Installed CLI certificates: {cli_dir}")
    for target in nss_targets:
        print(f"Updated NSS store: {target}")
    print("Restart open Firefox or Chrome/Chromium windows to reload NSS certificates.")


def install(name):
    local_user = os.environ.get("SITE_FILES_USER", "").strip()
    if not local_user:
        raise ValueError("SITE_FILES_USER is not configured")
    if not (STATE / "ca.crt").is_file() or not (STATE / "server.crt").is_file():
        raise ValueError("Server certificate is missing; run 'sudo site-files-certificate' first")

    device = AUTHORITY / "devices" / name
    if not device.exists():
        issue(name)
    elif (device / "revoked").exists():
        raise ValueError(
            f"Identity {name} has been revoked; pass a new replacement name to 'sudo site-files-client install <name>'"
        )
    else:
        authorized = (AUTHORITY / "authorized").read_text().splitlines() if (AUTHORITY / "authorized").exists() else []
        if fingerprint(device / "certificate.crt") not in authorized:
            publish()

    account = pwd.getpwnam(local_user)
    home = Path(account.pw_dir)
    if not home.is_dir():
        raise ValueError(f"Home directory {home} for {local_user} does not exist")

    server_ca = (STATE / "ca.crt").read_bytes()
    client_ca = (AUTHORITY / "ca.crt").read_bytes()
    client_cert = (device / "certificate.crt").read_bytes()
    client_key = (device / "key.pem").read_bytes()
    p12_password = secrets.token_urlsafe(32)
    p12_bytes = openssl(
        "pkcs12",
        "-export",
        "-in",
        device / "certificate.crt",
        "-inkey",
        device / "key.pem",
        "-certfile",
        AUTHORITY / "ca.crt",
        "-name",
        f"site-files ({name})",
        "-iter",
        "100000",
        "-passout",
        "stdin",
        data=(p12_password + "\n").encode(),
    )

    pid = os.fork()
    if pid == 0:
        try:
            os.umask(0o077)
            os.setgroups([])
            os.setgid(account.pw_gid)
            os.setuid(account.pw_uid)
            os.environ["HOME"] = str(home)
            install_as_user(home, server_ca, client_cert + client_ca, client_key, p12_bytes, p12_password)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            os._exit(1)
        os._exit(0)

    _, status = os.waitpid(pid, 0)
    if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0:
        raise ValueError(f"Local certificate installation for {local_user} failed")


def main():
    parser = argparse.ArgumentParser(prog="site-files-client", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="initialize the device CA (also run by the service)")
    commands.add_parser("list", help="list device status, certificate expiry and SHA-256")
    install_cmd = commands.add_parser(
        "install",
        help="issue or reuse a local identity and install trust into local browsers and CLI config",
    )
    install_cmd.add_argument(
        "name",
        nargs="?",
        default=socket.gethostname(),
        help="device name (defaults to host name)",
    )
    for command in ("issue", "export", "revoke"):
        sub = commands.add_parser(command)
        sub.add_argument("name", help="device name: letters, numbers, dot, underscore or hyphen")
        if command == "export":
            sub.add_argument(
                "--output-dir",
                required=True,
                type=Path,
                help="new directory for iOS, Android and Windows certificate files",
            )
    args = parser.parse_args()
    if hasattr(args, "name") and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", args.name):
        parser.error("Use a device name starting with a letter or number, at most 64 characters")
    if os.geteuid() != 0:
        parser.error("Run site-files-client with sudo")
    os.umask(0o077)
    try:
        (STATE / "private").mkdir(mode=0o700, parents=True, exist_ok=True)
        with (STATE / "private/client.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            initialize()
            if args.command == "issue":
                issue(args.name)
            elif args.command == "install":
                install(args.name)
            elif args.command == "export":
                export(args.name, args.output_dir)
            elif args.command == "revoke":
                device = AUTHORITY / "devices" / args.name
                (device / "revoked").touch()
                publish()
                print(f"Revoked {args.name}; HTTPS connections closed")
            elif args.command == "list":
                for device in sorted((AUTHORITY / "devices").iterdir()):
                    status = "revoked" if (device / "revoked").exists() else "enabled"
                    expiry = (
                        openssl("x509", "-in", device / "certificate.crt", "-noout", "-enddate")
                        .decode()
                        .strip()
                    )
                    print(f"{device.name}\t{status}\t{expiry}\t{fingerprint(device / 'certificate.crt')}")
    except (ValueError, OSError, EOFError, subprocess.SubprocessError) as error:
        print(f"site-files-client: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
