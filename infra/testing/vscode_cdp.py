"""Playwright CDP controller for sandboxed Electron / VS Code windows across PID namespaces."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import time

from playwright.sync_api import (
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
)

try:
    from .runtime import cleanup_step, managed_process, wait_for
except ImportError:
    from runtime import cleanup_step, managed_process, wait_for


def attach_cdp(playwright, port, check_alive, timeout=90):
    last_error = None

    def connect():
        nonlocal last_error
        check_alive()
        try:
            return playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=3000)
        except PlaywrightError as error:
            if not isinstance(error, PlaywrightTimeoutError) and not any(
                reason in str(error)
                for reason in ("ECONNREFUSED", "ECONNRESET", "socket hang up")
            ):
                raise
            last_error = error
            return None

    try:
        return wait_for(connect, "application debugging endpoint", timeout=timeout)
    except AssertionError as error:
        if last_error:
            error.add_note("Last CDP connection error: " + str(last_error))
        raise


def gui_pids(port, namespace_pid=None, executable="code"):
    """Locate the main Electron GUI process across desktop scopes and sandbox PID namespaces."""
    accepted_names = {executable, executable + "-wrapped", "electron"}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            arguments = (entry / "cmdline").read_bytes().replace(b"\0", b" ").split()
            if f"--remote-debugging-port={port}".encode() not in arguments:
                continue
            if any(arg.startswith(b"--type=") for arg in arguments):
                continue
            if namespace_pid is not None:
                ids = next(
                    line.split()[1:]
                    for line in (entry / "status").read_text().splitlines()
                    if line.startswith("NSpid:")
                )
                if ids[-1] != str(namespace_pid):
                    continue
            else:
                if Path(os.fsdecode(arguments[0])).name.lstrip(".") not in accepted_names:
                    continue
                if b"ELECTRON_RUN_AS_NODE=1" in (entry / "environ").read_bytes().split(b"\0"):
                    continue
            yield int(entry.name)
        except (FileNotFoundError, ProcessLookupError, PermissionError, StopIteration):
            continue


def retain_wm_windows(artifacts_dir, name):
    artifacts_dir = Path(artifacts_dir)
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower().split(":")
    if "sway" in desktop and shutil.which("swaymsg"):
        tree = subprocess.run(
            ["swaymsg", "-t", "get_tree"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
        (artifacts_dir / (name + "-windows.json")).write_text(tree)


@contextmanager
def vscode_electron_session(
    playwright,
    arguments,
    *,
    port=9223,
    artifacts_dir,
    name="vscode",
    state_dict=None,
    on_phase=None,
    on_failure=None,
):
    """Launch VS Code with CDP enabled, track its real GUI process via NSpid, and yield the workbench Page."""
    artifacts_dir = Path(artifacts_dir)
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    state = state_dict if state_dict is not None else {}
    network_log = artifacts_dir / (name + "-network.json")

    def emit_phase(phase_name, **details):
        if on_phase is not None:
            on_phase(phase_name, **details)
        else:
            state.update(details, phase=phase_name)

    emit_phase(
        "launch",
        command=arguments,
        executable=shutil.which(arguments[0]),
        session=os.environ.get("XDG_CURRENT_DESKTOP"),
        sessionType=os.environ.get("XDG_SESSION_TYPE"),
    )

    with managed_process(
        artifacts_dir / (name + ".log"),
        [*arguments, f"--remote-debugging-port={port}", f"--log-net-log={network_log}"],
    ) as process:
        browser = page = gui_process = None

        def watch_gui(pid):
            nonlocal gui_process
            group = next(
                line[3:]
                for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines()
                if line.startswith("0::")
            )
            state["guiUnit"] = next(
                part
                for part in reversed(Path(group).parts)
                if part.endswith((".scope", ".service"))
            )
            if state.get("guiPid") == pid:
                return
            descriptor = os.pidfd_open(pid)
            if gui_process is not None:
                os.close(gui_process)
            gui_process = descriptor
            state["guiPid"] = pid
            state["guiCommand"] = Path(f"/proc/{pid}/cmdline").read_text().rstrip("\0").split("\0")
            try:
                environment = dict(
                    item.split("=", 1)
                    for item in Path(f"/proc/{pid}/environ").read_text().split("\0")
                    if "=" in item
                )
                state["guiEnvironment"] = {
                    key: environment.get(key)
                    for key in ("NIXOS_OZONE_WL", "GTK_IM_MODULE", "GTK_IM_MODULE_FILE", "WAYLAND_DISPLAY")
                }
            except PermissionError as error:
                state["guiEnvironmentError"] = str(error)

        def alive():
            if gui_process is None:
                pid = next(gui_pids(port), None)
                if pid is not None:
                    watch_gui(pid)
            if gui_process is not None and select.select([gui_process], [], [], 0)[0]:
                raise AssertionError(
                    f"{name} GUI process {state.get('guiPid')} exited during {state.get('phase')}"
                )
            if process.poll() not in (None, 0):
                raise AssertionError(f"{name} launcher exited with {process.returncode}")
            if browser is not None and not browser.is_connected():
                raise AssertionError(f"{name} debugging connection closed during {state.get('phase')}")

        try:
            emit_phase("debugging-endpoint", launcherPid=process.pid)
            browser = attach_cdp(playwright, port, alive)
            session = browser.new_browser_cdp_session()
            processes = session.send("SystemInfo.getProcessInfo")
            state["debuggerPid"] = next(
                int(item["id"])
                for item in processes["processInfo"]
                if item["type"] == "browser"
            )
            candidates = list(gui_pids(port, state["debuggerPid"]))
            assert len(candidates) == 1, f"Cannot identify {name} GUI in this execution: {candidates}"
            watch_gui(candidates[0])
            emit_phase("window", runtime=session.send("Browser.getVersion"), guiPid=state["guiPid"])

            def application_page():
                alive()
                for context in browser.contexts:
                    for candidate in context.pages:
                        if "workbench" in candidate.url:
                            return candidate
                if browser.contexts:
                    try:
                        browser.contexts[0].wait_for_event("page", timeout=500)
                    except PlaywrightTimeoutError:
                        pass
                return None

            page = wait_for(application_page, "application window")
            page.set_default_timeout(30000)
            page.on(
                "requestfailed",
                lambda request: print(
                    name + " request failed:",
                    request.url.partition("?")[0],
                    request.failure,
                    flush=True,
                ),
            )
            emit_phase("window-ready", userAgent=page.evaluate("navigator.userAgent"))
            retain_wm_windows(artifacts_dir, name)
            yield page
            retain_wm_windows(artifacts_dir, name)
            page.screenshot(path=str(artifacts_dir / (name + ".png")))
        except Exception as error:
            if on_failure is not None:
                on_failure(error)
            if page is not None:
                with cleanup_step(name + " text"):
                    (artifacts_dir / (name + "-failure.txt")).write_text(
                        page.locator("body").inner_text(timeout=5000)
                    )
                with cleanup_step(name + " accessibility"):
                    accessibility = page.locator("body").aria_snapshot(timeout=5000)
                    (artifacts_dir / (name + "-accessibility.txt")).write_text(accessibility)
                    print(name + " window at failure:\n" + accessibility, flush=True)
                with cleanup_step(name + " screenshot"):
                    page.screenshot(path=str(artifacts_dir / (name + "-failure.png")), timeout=5000)
            with cleanup_step(name + " windows"):
                retain_wm_windows(artifacts_dir, name)
            raise
        finally:
            with cleanup_step(name + " process discovery"):
                if gui_process is None:
                    pid = next(gui_pids(port), None)
                    if pid is not None:
                        watch_gui(pid)
            with cleanup_step(name + " logs"):
                code_logs = Path.home() / ".config/Code/logs"
                if name == "vscode" and code_logs.exists():
                    dest_logs = artifacts_dir / "vscode-logs"
                    shutil.rmtree(dest_logs, ignore_errors=True)
                    subprocess.run(
                        ["cp", "-a", str(code_logs), str(dest_logs)],
                        check=True,
                        timeout=10,
                    )
            emit_phase("closing", launcherExit=process.poll())
            try:
                if page is not None and not page.is_closed():
                    page.close(run_before_unload=True)
            except PlaywrightError:
                pass
            if gui_process is not None:
                try:
                    if not select.select([gui_process], [], [], 10)[0]:
                        signal.pidfd_send_signal(gui_process, signal.SIGTERM)
                        select.select([gui_process], [], [], 10)
                except ProcessLookupError:
                    pass
                finally:
                    state["guiStopped"] = bool(select.select([gui_process], [], [], 0)[0])
                    os.close(gui_process)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            emit_phase("closed", launcherExit=process.poll())


def reopen_in_devcontainer(
    page,
    workspace,
    *,
    expected_host_label="Dev Container",
    timeout=240,
):
    """Allow separate deadlines for the command, Docker startup and remote attachment."""
    workspace = Path(workspace)
    browser = page.context.browser
    phase = "'Dev Containers: Reopen in Container' action"
    deadline = time.monotonic() + min(45, timeout)
    last_error = last_host_text = None

    def remaining():
        left = deadline - time.monotonic()
        if page.is_closed():
            reason = "VS Code page closed"
        elif browser is not None and not browser.is_connected():
            reason = "VS Code debugging connection closed"
        elif left <= 0:
            reason = "Timed out"
        else:
            return left
        detail = f"{reason} waiting for {phase}"
        if last_host_text is not None:
            detail += f", last status.host={last_host_text!r}"
        if last_error is not None:
            detail += f", last error: {last_error}"
        raise AssertionError(detail) from last_error

    def milliseconds(limit=5000):
        return min(limit, remaining() * 1000)

    def retryable(error):
        return isinstance(error, PlaywrightTimeoutError) or any(
            message in str(error)
            for message in ("Execution context was destroyed", "Element is not attached to the DOM")
        )

    workbench = page.locator(".monaco-workbench")
    reopen_btn = page.get_by_role("button", name="Reopen in Container", exact=True)
    palette = page.locator(".quick-input-widget input.input")
    command_row = page.locator(
        ".quick-input-list .monaco-list-row",
        has_text=re.compile(r"^Dev Containers: Reopen in Container\b"),
    ).first
    while True:
        try:
            if last_error is not None and palette.is_visible(timeout=milliseconds()):
                remaining()
                page.keyboard.press("Escape")
            action = reopen_btn
            if not reopen_btn.is_visible(timeout=milliseconds()):
                if not palette.is_visible(timeout=milliseconds()):
                    workbench.click(position={"x": 8, "y": 8}, timeout=milliseconds())
                    remaining()
                    page.keyboard.press("F1")
                    palette.wait_for(state="visible", timeout=milliseconds())
                palette.fill(">", timeout=milliseconds())
                palette.fill(">Dev Containers: Reopen in Container", timeout=milliseconds())
                command_row.wait_for(state="visible", timeout=milliseconds(1500))
                action = command_row
            # A navigation after dispatch belongs to the attachment phase.
            action.click(timeout=milliseconds(), no_wait_after=True)
            remaining()
            break
        except PlaywrightError as error:
            if not retryable(error):
                raise
            last_error = error
            time.sleep(min(0.5, remaining()))

    phase = f"development container for {workspace}"
    deadline = time.monotonic() + timeout
    last_error = None
    while True:
        try:
            containers = subprocess.run(
                ["docker", "ps", "-q", "--filter", f"label=devcontainer.local_folder={workspace}"],
                capture_output=True, text=True, check=True, timeout=min(15, remaining()),
            ).stdout.strip()
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or "").strip()[-500:]
            raise RuntimeError(f"docker ps exited with status {error.returncode}: {detail}") from error
        if containers:
            remaining()
            container_id = containers.splitlines()[0]
            break
        # Let synchronous Playwright process close and disconnect events between Docker polls.
        page.wait_for_timeout(timeout=milliseconds(500))

    phase = f"VS Code remote attachment (expected {expected_host_label!r})"
    deadline = time.monotonic() + timeout
    remote = page.locator('.statusbar-item[id="status.host"]')
    while True:
        try:
            workbench.wait_for(timeout=milliseconds())
            last_host_text = remote.inner_text(timeout=milliseconds())
            pending = last_host_text.lstrip().startswith(("Disconnected from ", "Reconnecting to "))
            if expected_host_label in last_host_text and not pending:
                remaining()
                return container_id
        except PlaywrightError as error:
            if not retryable(error):
                raise
            last_error = error
        time.sleep(min(1, remaining()))
