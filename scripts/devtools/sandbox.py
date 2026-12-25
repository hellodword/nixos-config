"""Launch a declared tool with project-local storage and explicit host access."""
from contextlib import ExitStack
import fcntl
import grp
import json
import os
from pathlib import Path
import pwd
import signal
from string import Template
import subprocess
import sys
import tempfile
import time


MASKED_PROJECT_DIRS = ("tmp", ".wrangler", ".config", ".secrets", ".codex")
STOP_TIMEOUT = 30.0


def pid1_ready(child_pid, sig):
    child = Path(f"/proc/{child_pid}")
    try:
        status = (child / "status").read_bytes().splitlines()
        blocked = next((int(line.split()[1], 16) for line in status if line.startswith(b"SigBlk:")), 0)
        # During sigtimedwait Linux temporarily clears SigBlk. tini forks its
        # child after installing the mask, so a ready group proves both steps.
        if not blocked & (1 << (sig - 1)) and b"Name:\ttini" not in status:
            return False
        children = (child / "task" / str(child_pid) / "children").read_text().split()
    except (FileNotFoundError, ProcessLookupError):
        return False
    for gc in children:
        try:
            stat = Path(f"/proc/{gc}/stat").read_bytes()
        except (FileNotFoundError, ProcessLookupError):
            continue
        # comm may itself contain whitespace or ')'. pgrp follows state and ppid.
        fields = stat.rpartition(b")")[2].split()
        if len(fields) >= 3 and fields[2] == gc.encode():
            return True
    return False


def static_etc_mounts(directory, static, store):
    # Keep intermediate store entries that a final realpath would skip. Bubblewrap
    # binds /etc/static at its own name, so its backing directory is already visible.
    def trace(path, references):
        current = Path(path.anchor)
        for part in path.parts[1:]:
            current = current.parent if part == ".." else current / part
            if current == static:
                references.add(static)
            else:
                if current.parent == store:
                    references.add(current)
                if current.is_symlink():
                    current = trace(current.parent / current.readlink(), references)
        return current

    mounts = set()
    directories = [directory]
    visited = set()
    while directories:
        directory = directories.pop()
        resolved = directory.resolve()
        if resolved in visited:
            continue
        visited.add(resolved)
        for link in directory.rglob("*"):
            if not link.is_symlink() or not link.exists():
                continue
            references = set()
            target = trace(link, references).resolve()
            if static in references and store in target.parents:
                mounts.update(references)
                mounts.add(store / target.relative_to(store).parts[0])
                if target.is_dir():
                    directories.append(link)
    return mounts


def main():
    policy = json.loads(Path(sys.argv[1]).read_text())
    arguments = sys.argv[2:]
    help_query = bool(arguments) and arguments[0] in {"-h", "--help", "-V", "--version", "version", "help"}
    top = subprocess.run([policy["git"], "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    cwd, home = Path.cwd(), Path.home()
    os.umask(0o077)

    with ExitStack() as stack:
        if top.returncode == 0:
            root = Path(top.stdout.strip()).resolve()
            in_repo = True
        elif not policy["project"] or help_query:
            root = Path(stack.enter_context(
                tempfile.TemporaryDirectory(prefix=f"nixos-config-tool-{policy['name']}-")
            )).resolve()
            in_repo = False
        else:
            raise RuntimeError("run this tool inside a Git checkout")

        def directory(path):
            if not path.resolve().is_relative_to(root):
                raise RuntimeError(f"tool directory must stay inside the project: {path}")
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.chmod(0o700)
            return path

        storage = directory(root / "tmp/.cache/nixos-config-tools" / policy["name"])
        cache, logs, temporary = [directory(storage / name) for name in ("cache", "logs", "tmp")]
        rules = "".join(
            f"e {json.dumps(str(path).replace('%', '%%'), ensure_ascii=False)} - - - {age} -\n"
            for path, age in ((cache, "30d"), (logs, "30d"), (temporary, "1d")))
        subprocess.run([policy["tmpfiles"], "--user", "--clean", "-"], input=rules, text=True, check=True)

        def lock(path):
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_SH)

        lock(cache)
        lock(logs)
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="run-", dir=temporary)))
        lock(work)
        args = [policy["bwrap"], "--unshare-all", "--unshare-user", "--disable-userns",
                "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv",
                "--tmpfs", "/", "--proc", "/proc", "--dev", "/dev"]
        if policy["network"]:
            args += ["--share-net"]

        etc_directories = set()
        coverage = []
        masked = []
        mount_start = len(args)

        def mount(source, destination=None, writable=False):
            source = Path(source)
            if source.exists():
                target = Path(destination or source)
                args.extend(["--bind" if writable else "--ro-bind", str(source), str(target)])
                kind = "rw" if writable else "ro"
                # A mapped parent such as the private /tmp can lack the host cwd.
                if source != target and cwd.is_relative_to(target) and not (source / cwd.relative_to(target)).is_dir():
                    kind = None
                coverage.append((target, kind, len(args), len(masked)))
                if not policy["nix"] and source.is_relative_to("/etc") and source.is_dir():
                    etc_directories.add(source)

        # HOME or the checkout can itself be below /tmp.
        mount(work, "/tmp", writable=True)
        if policy["nix"]:
            mount("/nix/store")
            mount("/nix/var/nix/daemon-socket")
            mount("/etc/nix")
            mount("/etc/static")
            mount(home / ".config/nix")
        else:
            args += ["--dir", "/nix/store"]
            for path in Path(policy["closure"]).read_text().splitlines():
                mount(path)
        for path in ("/etc/resolv.conf", "/etc/hosts"):
            mount(path)
        mount(policy["ca"], "/etc/ssl/certs/ca-certificates.crt")
        mount(policy["nsswitch"], "/etc/nsswitch.conf")
        args += ["--symlink", policy["shell"], "/bin/sh", "--symlink", policy["shell"], "/bin/bash",
                 "--dir", str(home / ".config")]
        passwd = work / "passwd"
        passwd.write_text(f"{pwd.getpwuid(os.getuid()).pw_name}:x:{os.getuid()}:{os.getgid()}:Tool:{home}:/bin/sh\n")
        group = work / "group"
        group.write_text(f"{grp.getgrgid(os.getgid()).gr_name}:x:{os.getgid()}:\n")
        mount(passwd, "/etc/passwd")
        mount(group, "/etc/group")

        def mask(path):
            if path.is_dir() and not path.is_symlink():
                args.extend(["--tmpfs", str(path)])
                masked.append(str(path))
                coverage.append((path, "mask", len(args), len(masked)))
            elif path.exists() or path.is_symlink():
                args.extend(["--ro-bind", "/dev/null", str(path)])

        def mask_project_secrets(base):
            for name in (*MASKED_PROJECT_DIRS, "keys.txt"):
                mask(base / name)
            for key_file in sorted(base.glob("*.key")):
                mask(key_file)

        writable_roots = [directory(root / name).resolve() for name in policy["writable"]]
        if policy["project"] and in_repo:
            mount(root)
            # Decrypted deployment files and local credentials need explicit grants.
            mask_project_secrets(root)
        for writable_path in writable_roots:
            mount(writable_path, writable=True)
        mount(cache, writable=True)
        mount(logs, writable=True)

        environment = {
            "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_CACHE_HOME": str(cache), "XDG_STATE_HOME": "/tmp/state", "TMPDIR": "/tmp",
            "PATH": policy["path"], "LANG": "C.UTF-8", "PWD": str(cwd),
            "TERMINFO_DIRS": policy["terminfo"],
            "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
        }
        if policy["nix"]:
            nix_cache = home / ".cache/nix"
            nix_cache.mkdir(parents=True, exist_ok=True)
            mount(nix_cache, cache / "nix", writable=True)
            environment["NIX_REMOTE"] = "daemon"
        locations = dict(PROJECT=root, HOME=home, CWD=cwd, CACHE=cache, LOGS=logs)

        def expand(value):
            return Template(value).substitute(locations)

        for paths, writable in ((policy["roPaths"], False), (policy["extraWritablePaths"] + policy["rwPaths"], True)):
            for spec in paths:
                if isinstance(spec, str):
                    spec = {"source": spec}
                source = Path(expand(spec["source"]))
                if spec.get("create"):
                    directory(source)
                mount(source, expand(spec.get("target", spec["source"])), writable=writable)

        for name in policy["maskedRelPaths"]:
            mask(root / name)

        cwd_state, view_at, remount_at = next(
            ((kind, end, count) for target, kind, end, count in reversed(coverage) if cwd.is_relative_to(target)),
            (None, mount_start, 0),
        )
        if not (policy["project"] and in_repo) and cwd_state in ("ro", "rw") and cwd not in (Path("/"), Path("/tmp")):
            args, later_mounts = args[:view_at], args[view_at:]
            masked, later_masked = masked[:remount_at], masked[remount_at:]
            mask_project_secrets(cwd)
            if cache.is_relative_to(cwd):
                mount(cache, writable=True)
                if policy["nix"]:
                    mount(home / ".cache/nix", cache / "nix", writable=True)
            if logs.is_relative_to(cwd):
                mount(logs, writable=True)
            args.extend(later_mounts)
            masked.extend(later_masked)
        subdirs = policy["roCwdWritableSubdirs"]
        markers = policy["roCwdMarkers"]
        if cwd_state != "mask" and subdirs and (not markers or any((cwd / name).is_file() for name in markers)):
            # Insert the cwd view above its covering mount so later child masks and binds survive.
            args, later_mounts = args[:view_at], args[view_at:]
            args += ["--tmpfs", str(cwd)]
            for entry in sorted(cwd.iterdir()):
                if entry.name in subdirs:
                    continue
                if entry.is_symlink():
                    args += ["--symlink", os.readlink(entry), str(entry)]
                else:
                    mount(entry)
            for name in subdirs:
                state = directory(work / "cwd" / name)
                mount(state, cwd / name, writable=True)
            args.extend(later_mounts)
            masked.insert(remount_at, str(cwd))
        elif cwd_state in (None, "mask"):
            args += ["--dir", str(cwd)]

        agent = os.environ.get("SSH_AUTH_SOCK")
        if policy["forwardSshAgent"] and agent and Path(agent).is_absolute() and Path(agent).is_socket():
            mount(agent)
            environment["SSH_AUTH_SOCK"] = agent
        static = Path("/etc/static")
        if etc_directories and static.is_dir():
            dependencies = set()
            for source in etc_directories:
                dependencies.update(static_etc_mounts(source, static, Path("/nix/store")))
            for path in sorted(dependencies):
                mount(path)
        variables = ["TERM", "COLORTERM", "NO_COLOR", "CI"] + policy["passEnvironment"]
        if policy["network"]:
            variables += ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                          "http_proxy", "https_proxy", "all_proxy", "no_proxy"]
        environment.update({key: os.environ[key] for key in variables if key in os.environ})
        environment.update({key: expand(value) for key, value in policy["extraEnvironment"].items()})
        for key, value in environment.items():
            args += ["--setenv", key, value]
        for path in reversed(masked):
            args += ["--remount-ro", path]
        info_read, info_write = os.pipe()
        args += ["--chdir", str(cwd), "--remount-ro", "/", "--as-pid-1", "--info-fd", str(info_write),
                 "--", policy["init"], "-g", "--", policy["command"], *arguments]
        return run_supervised(args, info_read, info_write, stack)


def run_supervised(args, info_read, info_write, stack, *, stop_timeout=STOP_TIMEOUT):
    child_fd, child_pid, deadline, pending = None, None, None, None

    def stop(signum, _frame):
        nonlocal deadline, pending
        if deadline is None:
            deadline = time.monotonic() + stop_timeout
        pending = signum

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
        signal.signal(signum, stop)
    try:
        process = subprocess.Popen(args, pass_fds=(info_write,), process_group=0)
    finally:
        os.close(info_write)
    with os.fdopen(info_read) as information:
        data = information.read()
    if data:
        child_pid = json.loads(data)["child-pid"]
        try:
            fd = os.pidfd_open(child_pid)
            stack.callback(os.close, fd)
            # Keep bwrap unreaped until this check. It forks no other child
            # after writing --info-fd, even if this PID has been recycled.
            if f"PPid:\t{process.pid}".encode() in Path(f"/proc/{child_pid}/status").read_bytes().splitlines():
                child_fd = fd
        except (FileNotFoundError, ProcessLookupError):
            pass
    while True:
        result = process.poll()
        if result is not None:
            break
        signum = pending
        if signum is not None and child_fd is not None and pid1_ready(child_pid, signum):
            try:
                signal.pidfd_send_signal(child_fd, signum)
            except ProcessLookupError:
                pass
            if pending == signum:
                pending = None
        if deadline is not None and time.monotonic() >= deadline:
            if child_fd is not None:
                try:
                    signal.pidfd_send_signal(child_fd, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.kill()
            pending = None
        try:
            process.wait(timeout=0.005 if pending is not None else 0.05)
        except subprocess.TimeoutExpired:
            pass
    return result if result >= 0 else 128 - result


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"tool sandbox: {error}", file=sys.stderr)
        sys.exit(1)
