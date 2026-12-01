"""Prepare FileBrowser Quantum, Dufs WebDAV, and Samba accounts from systemd credentials."""

import hashlib
import json
import os
from pathlib import Path
import pwd
import secrets
import sqlite3
import stat
import subprocess
import sys


CRYPT_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789./"


def write_private(path, text):
    temporary = path.with_suffix(path.suffix + ".new")
    temporary.write_text(text)
    temporary.chmod(0o600)
    temporary.replace(path)


def crypt_salt(master_salt, role):
    digest = hashlib.sha256(f"dufs:{master_salt}:{role}".encode()).digest()[:16]
    return "".join(CRYPT_ALPHABET[byte & 63] for byte in digest)


def filebrowser_config():
    document = {
        "http": {
            "socket": "/run/site-files-browser/filebrowser.sock",
            "trustProxyHeaders": True,
            "disableWebDAV": True,
        },
        "server": {
            "database": {
                "path": "/var/lib/site-files/browser/filebrowser.sqlite",
            },
            "cacheDir": "/var/lib/site-files/browser/cache",
            "filesystem": {
                "createFilePermission": "660",
                "createDirectoryPermission": "2770",
            },
            "sources": [
                {
                    "path": "/srv/files",
                    "name": "files",
                    "config": {
                        "private": True,
                        "defaultEnabled": True,
                        "defaultUserScope": "/user",
                        "defaultPermissions": {
                            "view": True,
                            "download": True,
                            "modify": True,
                            "delete": True,
                            "create": True,
                            "configured": True,
                        },
                    },
                }
            ],
        },
        "auth": {
            "tokenExpirationHours": 2160,
            "methods": {
                "password": {
                    "enabled": True,
                    "minLength": 1,
                }
            },
        },
        "frontend": {
            "name": "Files",
            "disableDefaultLinks": True,
            "disablePWAInstall": True,
            "styling": {
                "disableEventThemes": True,
            },
        },
    }
    return json.dumps(document, indent=2) + "\n"


def dufs_config(hashes):
    document = {
        "serve-path": "/srv/files",
        "bind": "/run/site-files-dav/dufs.sock",
        "allow-all": True,
        "log-format": "",
        "auth": [
            f"admin:{hashes['admin']}@/:rw",
            f"user:{hashes['user']}@/user:rw",
        ],
    }
    return json.dumps(document, indent=2) + "\n"


def reconcile_sqlite(db_path, revoke_sessions):
    full_permissions = {
        "view": True,
        "download": True,
        "modify": True,
        "delete": True,
        "create": True,
        "configured": True,
    }
    scopes = {"admin": "/", "user": "/user"}
    with sqlite3.connect(db_path) as connection:
        for role, scope in scopes.items():
            row = connection.execute(
                "SELECT user_data FROM users WHERE username = ?", (role,)
            ).fetchone()
            if row is None:
                raise RuntimeError(f"FileBrowser user {role} was not created")
            raw = row[0].decode() if isinstance(row[0], bytes) else row[0]
            data = json.loads(raw)
            data["showFirstLogin"] = False
            data.setdefault("settings", {})["showFirstLogin"] = False
            data.setdefault("profile", {}).setdefault("account", {})[
                "requirePasswordChange"
            ] = False
            data["backendScopes"] = [
                {
                    "path": "/srv/files",
                    "scope": scope,
                    "permissions": dict(full_permissions),
                }
            ]
            connection.execute(
                "UPDATE users SET perm_admin = ?, user_data = ? WHERE username = ?",
                (1 if role == "admin" else 0, json.dumps(data, separators=(",", ":")), role),
            )
        if revoke_sessions:
            connection.execute("DELETE FROM hashed_tokens")


def chown_tree(directory, uid, gid):
    os.chown(directory, uid, gid)
    os.chmod(directory, 0o770)
    for root, dirs, files in os.walk(directory):
        root_path = Path(root)
        for name in dirs:
            target = root_path / name
            os.chown(target, uid, gid, follow_symlinks=False)
            if not target.is_symlink():
                os.chmod(target, 0o770)
        for name in files:
            target = root_path / name
            os.chown(target, uid, gid, follow_symlinks=False)
            if not target.is_symlink() and stat.S_ISREG(target.lstat().st_mode):
                os.chmod(target, 0o660)


def main():
    samba_config, state_directory, browser_user = sys.argv[1:]
    state = Path(state_directory)
    browser_uid = pwd.getpwnam(browser_user).pw_uid
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    salt_file = state / "accounts/salt"
    if not salt_file.exists():
        write_private(salt_file, secrets.token_urlsafe(24))
    salt = salt_file.read_text().strip()

    passwords = {}
    for role in ("admin", "user"):
        password = (credentials / role).read_text().removesuffix("\n")
        if (
            not password
            or password != password.strip()
            or any(ord(c) < 32 or ord(c) == 127 for c in password)
            or len(password.encode()) > 72
        ):
            raise ValueError(
                f"{role}: supply a single-line password without surrounding whitespace, "
                "at most 72 UTF-8 bytes"
            )
        passwords[role] = password

    digest = hashlib.pbkdf2_hmac(
        "sha256",
        f"admin:{passwords['admin']}\nuser:{passwords['user']}".encode(),
        salt.encode(),
        200_000,
    ).hex()
    digest_file = state / "accounts/credentials.sha256"
    changed = not digest_file.exists() or digest_file.read_text().strip() != digest

    dufs_hashes = {}
    for role, password in passwords.items():
        subprocess.run(
            ["smbpasswd", "-c", samba_config, "-s", "-a", f"site-files-{role}"],
            input=f"{password}\n{password}\n",
            text=True,
            check=True,
        )
        dufs_hashes[role] = subprocess.check_output(
            ["openssl", "passwd", "-6", "-salt", crypt_salt(salt, role), "-stdin"],
            input=f"{password}\n",
            text=True,
        ).strip()

    write_private(state / "accounts/dufs.yaml", dufs_config(dufs_hashes))

    fb_config = state / "accounts/filebrowser.yaml"
    write_private(fb_config, filebrowser_config())

    for role, extra in (("admin", ["--admin"]), ("user", [])):
        result = subprocess.run(
            [
                "filebrowser-quantum",
                "-c",
                str(fb_config),
                "user",
                "set",
                role,
                *extra,
                "--password",
            ],
            input=f"{passwords[role]}\n",
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"filebrowser-quantum user set {role} failed (exit {result.returncode}):\n"
                f"{result.stdout}{result.stderr}"
            )

    reconcile_sqlite(state / "browser/filebrowser.sqlite", revoke_sessions=changed)
    chown_tree(state / "browser", browser_uid, 0)
    if changed:
        write_private(digest_file, digest + "\n")


if __name__ == "__main__":
    main()
