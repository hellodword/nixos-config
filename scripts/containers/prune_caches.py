"""Prune shared devcontainer caches inside an isolated, networkless container."""

import argparse
import contextlib
import fcntl
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from cache_layout import CACHE_LAYOUT_LABEL, parse_cache_layout

DEFAULT_IMAGE = "ghcr.io/hellodword/devcontainers-dev:latest"


def reject_symlink(path: Path) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"refusing symlinked cache directory: {path}")
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"cache path is not a directory: {path}")


def inspect_image_layout(image: str) -> tuple[bool, str, str]:
    result = subprocess.run(
        ["docker", "image", "inspect", image],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        err = result.stderr.strip()
        lower = err.lower()
        if "no such image" in lower or "no such object" in lower or "not found" in lower:
            return False, "", ""
        raise RuntimeError(err or f"docker image inspect failed for {image}")
    items = json.loads(result.stdout)
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        raise RuntimeError(f"unexpected docker image inspect output for {image}")
    info = items[0]
    image_id = info.get("Id")
    if not isinstance(image_id, str) or not image_id:
        raise RuntimeError(f"missing image Id for {image}")
    labels = (info.get("Config") or {}).get("Labels") or {}
    label_json = labels.get(CACHE_LAYOUT_LABEL) or ""
    return True, image_id, label_json


def resolve_cache_mounts(
    *,
    image: str,
    image_id: str,
    label_json: str,
) -> list[tuple[str, str, int]]:
    if label_json:
        return parse_cache_layout(label_json, f"image {image} ({image_id}) label {CACHE_LAYOUT_LABEL}")
    raise RuntimeError(
        f"image {image} ({image_id}) is missing label {CACHE_LAYOUT_LABEL}"
    )


def prepare_cache_dirs(cache_root: Path, mounts: list[tuple[str, str, int]]) -> None:
    reject_symlink(cache_root)
    cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    reject_symlink(cache_root)
    os.chmod(cache_root, 0o700)
    for name, _, mode in mounts:
        sub = cache_root / name
        reject_symlink(sub)
        if not sub.exists():
            sub.mkdir(mode=mode)
            reject_symlink(sub)
            os.chmod(sub, mode)
        else:
            reject_symlink(sub)


def candidate_roots(cache_root: Path, persist_root: str | None) -> set[str]:
    roots = {
        os.path.normpath(str(cache_root)),
        os.path.normpath(os.path.realpath(cache_root)),
    }
    if persist_root:
        prefix = persist_root.rstrip("/")
        if prefix:
            roots |= {
                os.path.normpath(prefix + item)
                for item in roots
                if item.startswith("/") and not item.startswith(prefix + "/")
            }
    return roots


def try_lock_cache_root(cache_root: Path) -> int | None:
    fd = os.open(cache_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _is_missing_object_error(stderr: str) -> bool:
    lines = [line.strip().lower() for line in stderr.splitlines() if line.strip()]
    return bool(lines) and all(
        "no such object" in line
        or "no such container" in line
        or "not found" in line
        for line in lines
    )


def caches_in_use(roots: set[str]) -> bool:
    ids = subprocess.check_output(["docker", "ps", "-q"], text=True).split()
    for start in range(0, len(ids), 100):
        result = subprocess.run(
            ["docker", "inspect", *ids[start : start + 100]],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            if not _is_missing_object_error(result.stderr):
                raise RuntimeError(result.stderr.strip() or "docker inspect failed")
            if not result.stdout.strip():
                continue
        containers = json.loads(result.stdout)
        for container in containers:
            for mount in container.get("Mounts") or []:
                source = mount.get("Source")
                if not source:
                    continue
                normalized = os.path.normpath(source)
                if any(
                    normalized == root or normalized.startswith(root + "/")
                    for root in roots
                ):
                    return True
    return False


def default_cache_root() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    return Path(state_home) / "devcontainers/cache"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="devcontainer-cache-prune",
        description=__doc__,
    )
    parser.add_argument("--cache-root", type=Path, default=None)
    parser.add_argument("--persist-root", default=None)
    parser.add_argument("--image", default=DEFAULT_IMAGE)
    parser.add_argument(
        "--require-image",
        action="store_true",
        help="fail instead of skipping when the prune container image is not present locally",
    )
    args, passthrough = parser.parse_known_args(argv)
    if passthrough[:1] == ["--"]:
        passthrough = passthrough[1:]

    cache_root = (args.cache_root or default_cache_root()).expanduser()
    dry_run = "--dry-run" in passthrough
    present, image_id, label_json = inspect_image_layout(args.image)
    if not present:
        if args.require_image:
            print(
                f"devcontainer-cache-prune: image not present locally: {args.image}",
                file=sys.stderr,
            )
            return 1
        print(
            f"devcontainer-cache-prune: skipping, image not present locally: {args.image}",
            flush=True,
        )
        return 0

    mounts = resolve_cache_mounts(
        image=args.image,
        image_id=image_id,
        label_json=label_json,
    )
    volume_args: list[str] = []
    mode_args: list[str] = []
    explicit_idle = "--idle" in passthrough

    with contextlib.ExitStack() as stack:
        if dry_run:
            if not cache_root.exists():
                print(
                    f"devcontainer-cache-prune: skipping dry-run, cache root does not exist: {cache_root}",
                    flush=True,
                )
                return 0
            reject_symlink(cache_root)
            for mount_id, target, _ in mounts:
                pool = cache_root / mount_id
                if pool.exists():
                    reject_symlink(pool)
                    volume_args.extend(["-v", f"{pool}:{target}:ro"])
            if not volume_args:
                print(
                    f"devcontainer-cache-prune: skipping dry-run, no cache directories present in {cache_root}",
                    flush=True,
                )
                return 0
            if not explicit_idle:
                probe_fd = try_lock_cache_root(cache_root)
                if probe_fd is not None:
                    os.close(probe_fd)
                    roots = candidate_roots(cache_root, args.persist_root)
                    if not caches_in_use(roots):
                        mode_args.append("--idle")
        else:
            reject_symlink(cache_root)
            cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            reject_symlink(cache_root)
            os.chmod(cache_root, 0o700)
            lock_fd = try_lock_cache_root(cache_root)
            if lock_fd is not None:
                stack.callback(os.close, lock_fd)
            prepare_cache_dirs(cache_root, mounts)
            for mount_id, target, _ in mounts:
                volume_args.extend(["-v", f"{cache_root / mount_id}:{target}"])
            roots = candidate_roots(cache_root, args.persist_root)
            if explicit_idle:
                if lock_fd is None or caches_in_use(roots):
                    print(
                        "devcontainer-cache-prune: refusing --idle while devcontainer caches are in use",
                        file=sys.stderr,
                    )
                    return 1
            elif lock_fd is not None:
                if not caches_in_use(roots):
                    mode_args.append("--idle")
                else:
                    # Release the exclusive lock before non-idle pruning so devc launches proceed.
                    stack.close()

        command = [
            "docker",
            "run",
            "--pull=never",
            "--rm",
            "--network",
            "none",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--pids-limit=256",
            "--entrypoint",
            "/usr/bin/devcontainer-runtime",
            *volume_args,
            image_id,
            "prune-caches",
            *mode_args,
            *passthrough,
        ]
        return subprocess.run(command, check=False).returncode


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
        TypeError,
        ValueError,
    ) as exc:
        print(f"devcontainer-cache-prune: {exc}", file=sys.stderr)
        raise SystemExit(1)
