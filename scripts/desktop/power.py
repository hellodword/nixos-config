"""Rofi session actions with application and backup workload checks."""
import argparse
from collections import defaultdict
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


ACTIONS = ("Log out", "Reboot", "Power off")
DEVC_CONTAINER_LABEL = "org.nixos-config.devc=true"
SESSION_SOCKET_VARS = ("WAYLAND_DISPLAY", "SWAYSOCK", "DISPLAY")
STORE_ENTRY = re.compile(r"^[0-9a-df-np-sv-z]{32}-(.+)$")
SANDBOX_WRAPPERS = frozenset({"bwrap-exec", "bwrap", "tini"})
BWRAP_EXEC_FLAGS = frozenset({"--allow-userns"})
BWRAP_TWO_ARG_FLAGS = frozenset({
    "--bind", "--ro-bind", "--dev-bind", "--symlink", "--setenv", "--ro-bind-data",
})
APPLICATIONS = {
    "firefox": "Firefox", "firefox-bin": "Firefox",
    "chrome": "Chrome", "google-chrome": "Chrome", "google-chrome-stable": "Chrome",
    "chromium": "Chromium", "chromium-browser": "Chromium",
    "code": "VS Code", "bitwarden": "Bitwarden",
}
BACKUP_UNIT = re.compile(r"site-backup-.+-(automatic|backup|check|restore-test|maintenance)\.service")


def executable_name(value):
    path = Path(value)
    name = path.name
    if path.parent == Path("/nix/store"):
        match = STORE_ENTRY.match(name)
        if match:
            name = match.group(1)
    return name.removeprefix(".").removesuffix("-wrapped").lower()


def unwrap_sandbox_argv(argv):
    """Peel bwrap supervisor and init layers to locate the target command."""
    idx, total = 0, len(argv)
    while idx < total and argv[idx]:
        head = executable_name(argv[idx])
        if head == "bwrap-exec":
            i = idx + 1
            while i < total and argv[i].startswith("--"):
                if argv[i] == "--":
                    i += 1
                    break
                i += 1 if argv[i] in BWRAP_EXEC_FLAGS else 2
            if i >= total:
                break
            idx = i
        elif head == "bwrap":
            i = idx + 1
            while i < total and argv[i] != "--":
                i += 3 if argv[i] in BWRAP_TWO_ARG_FLAGS else 1
            if i >= total:
                break
            idx = i + 1
        elif head == "tini":
            if "--" not in argv[idx + 1:]:
                break
            idx = argv.index("--", idx + 1) + 1
        elif head.startswith("python") and idx + 2 < total and argv[idx + 2] == "--xwayland-init":
            if "--" not in argv[idx + 3:]:
                break
            idx = argv.index("--", idx + 3) + 1
        else:
            break
    return argv[idx:] if idx < total else []


def process_blockers(system_action, proc_root=Path("/proc")):
    groups = defaultdict(list)
    for process in proc_root.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            status = dict(line.split(":", 1) for line in (process / "status").read_text().splitlines() if ":" in line)
            uid = int(status["Uid"].split()[0])
            if status["State"].split()[0] == "Z" or (uid != os.getuid() and not system_action):
                continue
            argv = (process / "cmdline").read_bytes().rstrip(b"\0").decode(errors="replace").split("\0")
            if not argv[0]:
                continue
            names = {executable_name(argv[0])}
            target_argv = unwrap_sandbox_argv(argv)
            if target_argv and target_argv[0]:
                names.add(executable_name(target_argv[0]))
            else:
                target_argv = argv
            try:
                names.add(executable_name(os.readlink(process / "exe")))
            except PermissionError:
                pass
            label = None
            if any(name.startswith("qemu-system-") for name in names):
                label = "QEMU"
            elif names & {"virtualboxvm", "vboxheadless"}:
                label = "VirtualBox"
            elif uid == os.getuid():
                label = next((APPLICATIONS[name] for name in sorted(names) if name in APPLICATIONS), None)
                if label is None and any(name.startswith("electron") for name in names):
                    if any(value.endswith("/opt/Bitwarden/resources/app.asar") for value in target_argv[1:]):
                        label = "Bitwarden"
            if label:
                groups[label].append(int(process.name))
        except (OSError, UnicodeError):
            continue
    return [f"{label}: {len(pids)} process(es), PID " + ", ".join(map(str, sorted(pids)[:6]))
            + (", …" if len(pids) > 6 else "") for label, pids in sorted(groups.items())]


def run(command):
    return subprocess.run(command, check=True, capture_output=True, text=True,
                          timeout=15, env={**os.environ, "LC_ALL": "C"}).stdout


def backup_blockers(systemctl):
    units = {}
    output = run([systemctl, "--system", "--no-pager", "--no-legend", "--plain",
                  "list-units", "--all", "--type=service", "site-backup-*"])
    for line in output.splitlines():
        name, _load, active, sub, *_ = line.split()
        if BACKUP_UNIT.fullmatch(name) and active not in {"inactive", "failed"}:
            units[name] = f"{active}/{sub}"
    output = run([systemctl, "--system", "--no-pager", "--no-legend", "--plain", "list-jobs"])
    for line in output.splitlines():
        _job, name, operation, state, *_ = line.split()
        if BACKUP_UNIT.fullmatch(name):
            units[name] = f"{operation}/{state}"
    return [f"{name}: {state}" for name, state in sorted(units.items())]


def choose(rofi, prompt, choices):
    result = subprocess.run([rofi, "-dmenu", "-no-custom", "-format", "i", "-selected-row", "0",
                             "-p", prompt], input="\n".join(choices) + "\n", text=True, capture_output=True)
    if result.returncode == 1:
        return None
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Could not open the session menu")
    return choices[int(result.stdout.strip())]


def message(rofi, text):
    subprocess.run([rofi, "-e", text], check=False)


def clear_session_sockets(systemctl, dbus_update_env=None):
    env = {**os.environ, "LC_ALL": "C"}
    cmds = [[systemctl, "--user", "unset-environment", *SESSION_SOCKET_VARS]]
    dbus_tool = dbus_update_env or shutil.which("dbus-update-activation-environment")
    if dbus_tool:
        cmds.append([dbus_tool, *(f"{name}=" for name in SESSION_SOCKET_VARS)])
    for cmd in cmds:
        try:
            subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=5, env=env)
        except (OSError, subprocess.SubprocessError):
            pass


def logout_command(args, swaysock=None):
    if "sway" in os.environ.get("XDG_CURRENT_DESKTOP", "").split(":"):
        sock = os.environ.get("SWAYSOCK", "") if swaysock is None else swaysock
        return [args.swaymsg, *(["-s", sock] if sock else []), "exit"]
    raise RuntimeError("This desktop has no configured logout action")


def perform_logout(args):
    command = logout_command(args, swaysock=os.environ.get("SWAYSOCK", ""))
    clear_session_sockets(args.systemctl, getattr(args, "dbus_update_activation_environment", None))
    run(command)


def devc_blockers(docker=None):
    sys_docker = "/run/current-system/sw/bin/docker"
    docker_bin = docker or shutil.which("docker") or (sys_docker if os.access(sys_docker, os.X_OK) else None)
    if not docker_bin:
        return []
    try:
        result = subprocess.run(
            [docker_bin, "ps", "--filter", "status=running", "--filter",
             f"label={DEVC_CONTAINER_LABEL}", "--format", "{{.Names}}"],
            check=False, capture_output=True, text=True, timeout=5, env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return []
    names = sorted({line.strip() for line in result.stdout.splitlines() if line.strip()}) if result.returncode == 0 else []
    if not names:
        return []
    shown = ", ".join(names[:6]) + (", …" if len(names) > 6 else "")
    return [f"devc: {len(names)} container(s), {shown}"]


def show_blockers(args, action, system_action):
    blockers = process_blockers(system_action) + devc_blockers()
    if system_action:
        blockers += backup_blockers(args.systemctl)
    if blockers:
        message(args.rofi, action + " is waiting for:\n\n" + "\n".join(blockers)
                + "\n\nClose these applications or wait for the tasks, then try again.")
    return bool(blockers)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("rofi", "systemctl", "swaymsg"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--dbus-update-activation-environment")
    args = parser.parse_args()
    try:
        action = choose(args.rofi, "Session", ACTIONS)
        if action is None:
            return 0
        system_action = action != "Log out"
        command = ([args.systemctl, "--check-inhibitors=yes", "reboot" if action == "Reboot" else "poweroff"]
                   if system_action else logout_command(args))
        if show_blockers(args, action, system_action):
            return 0
        if choose(args.rofi, action, ("Cancel", action)) != action:
            return 0
        if show_blockers(args, action, system_action):
            return 0
        run(command) if system_action else perform_logout(args)
        return 0
    except (OSError, ValueError, IndexError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        detail = error.stderr.strip() if isinstance(error, subprocess.CalledProcessError) and error.stderr else str(error)
        print(f"desktop-power: {detail}", file=sys.stderr)
        message(args.rofi, "Could not complete the session action:\n\n" + detail)
        return 1


if __name__ == "__main__":
    sys.exit(main())
