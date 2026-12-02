"""Shared parser and validator for the devcontainers.nix.cache-layout OCI label."""

import json
from pathlib import Path
import re
import sys

CACHE_LAYOUT_LABEL = "devcontainers.nix.cache-layout"
MOUNT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
MODE_RE = re.compile(r"^0[0-7]{3}$")


def parse_cache_layout(raw_json: str, source: str) -> list[tuple[str, str, int]]:
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"invalid cache layout JSON from {source}: {exc}") from exc

    if not isinstance(data, dict):
        raise TypeError(f"cache layout in {source} must be a JSON object")
    if "version" in data and (type(data["version"]) is not int or data["version"] != 1):
        raise RuntimeError(f"unsupported cache layout version in {source}")
    mounts = data.get("mounts")
    if not isinstance(mounts, list):
        raise TypeError(f"cache layout mounts in {source} must be a list")
    if not mounts:
        raise RuntimeError(f"empty cache layout mounts in {source}")

    seen_ids: set[str] = set()
    seen_targets: set[str] = set()
    parsed: list[tuple[str, str, int]] = []
    for entry in mounts:
        if not isinstance(entry, dict):
            raise TypeError(f"invalid cache mount entry in {source}")
        mount_id = entry.get("id")
        target = entry.get("target")
        mode_str = entry.get("mode")
        if not isinstance(mount_id, str):
            raise TypeError(f"cache mount id in {source} must be a string")
        if not MOUNT_ID_RE.match(mount_id):
            raise RuntimeError(f"invalid cache mount id in {source}: {mount_id!r}")
        if mount_id in seen_ids:
            raise RuntimeError(f"duplicate cache mount id in {source}: {mount_id!r}")
        if not isinstance(target, str):
            raise TypeError(f"cache mount target in {source} must be a string")
        if (
            not target.startswith(("/home/vscode/", "/var/cache/"))
            or ".." in Path(target).parts
        ):
            raise RuntimeError(f"invalid cache mount target in {source}: {target!r}")
        if target in seen_targets:
            raise RuntimeError(f"duplicate cache mount target in {source}: {target!r}")
        if not isinstance(mode_str, str):
            raise TypeError(f"cache mount mode in {source} must be a string")
        if not MODE_RE.match(mode_str):
            raise RuntimeError(f"invalid cache mount mode in {source}: {mode_str!r}")
        seen_ids.add(mount_id)
        seen_targets.add(target)
        parsed.append((mount_id, target, int(mode_str, 8)))
    return parsed


def main(argv: list[str]) -> int:
    source = argv[0] if argv else f"label {CACHE_LAYOUT_LABEL}"
    try:
        entries = parse_cache_layout(sys.stdin.read(), source)
    except (RuntimeError, TypeError) as exc:
        print(f"cache-layout: {exc}", file=sys.stderr)
        return 1
    for mount_id, target, mode in entries:
        print(f"{mount_id}\t{target}\t0{mode:03o}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
