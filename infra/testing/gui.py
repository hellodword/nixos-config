"""QMP pointer/keyboard control, screendump capture, Tesseract OCR, and desktop session helpers."""

from contextlib import contextmanager
import base64
import csv
from datetime import timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time

TRANSIENT_SESSION_VARS = frozenset({
    "INVOCATION_ID",
    "JOURNAL_STREAM",
    "PWD",
    "SHLVL",
    "SYSTEMD_EXEC_PID",
    "_",
})


def ppm_dimensions(path):
    """Read (width, height) from a binary Netpbm P6 header without loading pixel data."""
    with Path(path).open("rb") as stream:
        tokens = []
        while len(tokens) < 4:
            byte = stream.read(1)
            if not byte:
                raise ValueError(f"Truncated PPM header: {path}")
            if byte == b"#":
                stream.readline()
            elif not byte.isspace():
                chunk = bytearray(byte)
                while True:
                    nxt = stream.read(1)
                    if not nxt or nxt.isspace():
                        break
                    if nxt == b"#":
                        stream.readline()
                        break
                    chunk.extend(nxt)
                tokens.append(chunk.decode("ascii"))
    if tokens[0] != "P6":
        raise ValueError(f"Expected binary P6 PPM header in {path}, got {tokens[0]!r}")
    return int(tokens[1]), int(tokens[2])


class Desktop:
    """Thread-safe owner for a QEMU guest monitor, native input, screenshots, and idle inhibition."""

    def __init__(self, machine, *, user="desktop", uid=1000):
        self.machine = machine
        self.user = user
        self.uid = uid
        self.input_lock = threading.RLock()
        self.idle_inhibited = False
        self.deadline = None
        self.input_error = None
        self.session_env = None

    def __getattr__(self, name):
        return getattr(self.machine, name)

    @contextmanager
    def action(self, deadline):
        previous = self.deadline
        self.deadline = min(deadline, previous) if previous is not None else deadline
        try:
            yield
        finally:
            self.deadline = previous

    def monitor(self, method, *args, timeout=None, **kwargs):
        with self.input_lock:
            if self.input_error is not None:
                raise RuntimeError("monitor delivery is unconfirmed") from self.input_error
            budget = remaining(self.deadline) if self.deadline is not None else 30
            timeout = min(timeout, budget) if timeout is not None else budget
            sock = self.machine.monitor
            previous = sock.gettimeout()
            sock.settimeout(timeout)
            try:
                return getattr(self.machine, method)(*args, **kwargs)
            except (TimeoutError, OSError) as error:
                self.input_error = error
                raise
            finally:
                sock.settimeout(previous)

    def send_monitor_command(self, command, timeout=None):
        return self.monitor("send_monitor_command", command, timeout=timeout)

    def send_key(self, *args, **kwargs):
        kwargs.setdefault("delay", timedelta(milliseconds=150))
        return self.monitor("send_key", *args, **kwargs)

    def send_chars(self, *args, **kwargs):
        kwargs.setdefault("delay", timedelta(milliseconds=150))
        return self.monitor("send_chars", *args, **kwargs)

    def click(self, x, y, width, height):
        self._pointer(x, y, width, height, click=True)

    def move_pointer(self, x, y, width, height):
        self._pointer(x, y, width, height, click=False)

    def _pointer(self, x, y, width, height, click):
        with self.input_lock:
            mice = self.send_monitor_command("info mice")
            tablet = re.search(r"Mouse #(\d+):[^\n]*\(absolute\)", mice)
            assert tablet, mice
            self.send_monitor_command("mouse_set " + tablet[1])
            client = self.machine.qmp_client
            assert client is not None

            def send(events):
                assert client.results.empty(), "QMP command still pending"
                client.writer.write(
                    json.dumps({"execute": "input-send-event", "arguments": {"events": events}}) + "\n"
                )
                client.writer.flush()
                deadline = self.deadline or time.monotonic() + 30
                while client.results.empty():
                    if time.monotonic() >= deadline:
                        self.input_error = TimeoutError("QMP input response deadline reached")
                        raise self.input_error
                    client.read_pending_messages()
                    time.sleep(0.01)
                return client.results.get_nowait()

            send([
                {"type": "abs", "data": {"axis": axis, "value": round(value * 32767 / (extent - 1))}}
                for axis, value, extent in (("x", x, width), ("y", y, height))
            ])
            if click:
                send([{"type": "btn", "data": {"button": "left", "down": True}}])
                time.sleep(0.15)
                send([{"type": "btn", "data": {"button": "left", "down": False}}])

    def capture_ppm(self, destination, timeout=None):
        deadline = self.deadline or time.monotonic() + 30
        if timeout is not None:
            deadline = min(deadline, time.monotonic() + timeout)
        destination = Path(destination)
        if not destination.is_absolute():
            destination = Path(self.machine.out_dir) / destination
        with self.input_lock:
            self.send_monitor_command(f"screendump {destination}", timeout=remaining(deadline))
        return destination

    def screenshot(self, filename, timeout=None):
        deadline = self.deadline or time.monotonic() + 30
        if timeout is not None:
            deadline = min(deadline, time.monotonic() + timeout)
        destination = Path(filename if "." in filename else filename + ".png")
        if not destination.is_absolute():
            destination = Path(self.machine.out_dir) / destination
        with self.input_lock, tempfile.TemporaryDirectory() as temporary:
            raw = Path(temporary) / "screen.ppm"
            self.capture_ppm(raw, timeout=remaining(deadline))
            with destination.open("wb") as stream:
                subprocess.run(
                    ["pnmtopng", str(raw)],
                    stdout=stream,
                    stderr=subprocess.PIPE,
                    check=True,
                    timeout=remaining(deadline),
                )

    def session_command(self, command, timeout=30):
        runtime_dir = f"/run/user/{self.uid}"
        return (
            f"runuser -u {shlex.quote(self.user)} -- env "
            f"XDG_RUNTIME_DIR={runtime_dir} DBUS_SESSION_BUS_ADDRESS=unix:path={runtime_dir}/bus "
            f"systemd-run --user --quiet --wait --pipe --collect --property=RuntimeMaxSec={timeout}s "
            + "sh -c "
            + shlex.quote(command)
        )

    def invalidate_session_env(self):
        self.session_env = None

    def refresh_session_env(self, timeout=30):
        encoded = self.machine.succeed(
            self.session_command("env -0 | base64 -w0", timeout=timeout),
            timeout=timeout,
        ).strip()
        parsed = {}
        for entry in base64.b64decode(encoded).split(b"\0"):
            if b"=" in entry:
                key, value = entry.decode("utf-8").split("=", 1)
                if key and key not in TRANSIENT_SESSION_VARS:
                    parsed[key] = value
        self.session_env = parsed
        return parsed

    def session_query(self, command):
        runtime_dir = f"/run/user/{self.uid}"
        base_env = {
            "HOME": f"/home/{self.user}",
            "USER": self.user,
            "LOGNAME": self.user,
            "XDG_RUNTIME_DIR": runtime_dir,
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime_dir}/bus",
            "PATH": f"/etc/profiles/per-user/{self.user}/bin:/run/current-system/sw/bin",
        }
        merged = base_env | (self.session_env or {})
        assignments = " ".join(f"{key}={shlex.quote(val)}" for key, val in sorted(merged.items()))
        return f"runuser -u {shlex.quote(self.user)} -- env -i {assignments} sh -c {shlex.quote(command)}"

    def inhibit_idle(self):
        if self.idle_inhibited:
            return
        runner = self.session_query if self.session_env else self.session_command
        self.session = self.machine.succeed(
            runner('printf %s "$XDG_CURRENT_DESKTOP"'), timeout=30
        )
        if "sway" in self.session:
            command = "systemctl --user stop swayidle.service || true"
        else:
            command = "systemd-run --user --collect --unit=vm-idle-inhibit vm-idle-inhibit"
        self.machine.succeed(self.session_command(command), timeout=30)
        if "KDE" in self.session:
            self.machine.wait_until_succeeds(
                f"test -f /run/user/{self.uid}/vm-idle-inhibited", timeout=30
            )
        self.idle_inhibited = True

    def resume_idle(self):
        if not self.idle_inhibited:
            return
        if "sway" in self.session:
            command = (
                "if systemctl --user list-unit-files swayidle.service | grep -q swayidle.service; "
                "then systemctl --user start swayidle.service; fi"
            )
        else:
            command = "systemctl --user stop vm-idle-inhibit.service"
        self.machine.succeed(self.session_command(command), timeout=30)
        self.idle_inhibited = False

    @contextmanager
    def allow_idle(self):
        running = self.idle_inhibited
        self.resume_idle()
        try:
            yield
        finally:
            if running:
                self.inhibit_idle()

    def shutdown(self):
        self.invalidate_session_env()
        if not self.machine.booted:
            return
        try:
            if not self.machine.connected:
                self.send_monitor_command("quit")
                self.machine.wait_for_shutdown(timeout=timedelta(seconds=10))
                return
            shell = self.machine.shell
            previous = shell.gettimeout()
            shell.settimeout(10)
            try:
                shell.sendall(b"poweroff\n")
            finally:
                shell.settimeout(previous)
            self.machine.wait_for_shutdown(timeout=timedelta(seconds=120))
        except Exception as error:
            try:
                self.machine.process.terminate()
                try:
                    self.machine.wait_for_shutdown(timeout=timedelta(seconds=10))
                except subprocess.TimeoutExpired:
                    self.machine.process.kill()
                    self.machine.wait_for_shutdown(timeout=timedelta(seconds=10))
            except Exception as cleanup:
                error.add_note("Releasing desktop VM: " + str(cleanup))
            raise

    def crash(self):
        self.invalidate_session_env()
        if self.machine.booted:
            self.send_monitor_command("quit")
            self.machine.wait_for_shutdown(timeout=timedelta(seconds=10))
            self.idle_inhibited = False

    def reboot(self):
        self.resume_idle()
        self.invalidate_session_env()
        self.machine.succeed("systemctl reboot --no-block", timeout=timedelta(seconds=10))
        self.machine.connected = False


def remaining(deadline):
    value = deadline - time.monotonic()
    if value <= 0:
        raise TimeoutError("desktop operation deadline reached")
    return value


def input_method(machine, user_command, active, deadline):
    """Confirm focused Fcitx5 context before delivering keyboard input."""
    command = "fcitx5-remote -s pinyin && fcitx5-remote -o" if active else "fcitx5-remote -c"
    machine.succeed(user_command(command), timeout=timedelta(seconds=remaining(deadline)))
    last = ""
    while time.monotonic() < deadline:
        status, last = machine.execute(
            user_command("fcitx5-remote; fcitx5-remote -n"), timeout=remaining(deadline)
        )
        lines = last.strip().splitlines()
        if status == 0 and lines and lines[0] == ("2" if active else "1"):
            if not active or lines[1:] == ["pinyin"]:
                return {"state": int(lines[0]), "method": lines[-1]}
        time.sleep(0.1)
    raise AssertionError(f"Fcitx {'activation' if active else 'deactivation'} timed out: {last!r}")


def focused_window(machine, user_command, deadline=None):
    query = '''case "$XDG_CURRENT_DESKTOP" in
      *sway*) swaymsg -t get_tree | jq -c 'first(.. | objects | select(.focused? == true) | {app_id, window_properties, name, pid})' ;;
      *KDE*) kdotool getwindowclassname "$(kdotool getactivewindow)" ;;
    esac
    '''
    return machine.succeed(
        user_command(query),
        timeout=timedelta(seconds=remaining(deadline) if deadline else 30),
    ).strip()


def wait_for_session(machine, session, user_command, *, target_unit=None, require_fcitx=True):
    owner = machine if isinstance(machine, Desktop) else getattr(user_command, "__self__", None)
    if owner is not None and hasattr(owner, "invalidate_session_env"):
        owner.invalidate_session_env()
    default_targets = {
        "sway": "site-sway.target",
        "KDE": "plasma-workspace.target",
    }
    target = target_unit if target_unit is not None else default_targets.get(session)
    if target:
        machine.wait_until_succeeds(user_command("systemctl --user is-active " + target), timeout=180)
    machine.wait_until_succeeds(
        user_command("systemctl --user show-environment | grep '^XDG_CURRENT_DESKTOP=.*" + session + "'"),
        timeout=60,
    )
    if require_fcitx:
        machine.wait_until_succeeds(
            user_command("busctl --user status org.fcitx.Fcitx5"), timeout=60
        )
    if owner is not None and hasattr(owner, "refresh_session_env"):
        owner.refresh_session_env()


def ocr_lines(tsv, scale=2):
    fragments = {}
    for row in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row["level"] != "5" or not row["text"].strip():
            continue
        key = tuple(row[field] for field in ("page_num", "block_num", "par_num", "line_num"))
        fragments.setdefault(key, []).append({
            "text": row["text"].strip(),
            "confidence": float(row["conf"]),
            **{field: int(row[field]) / scale for field in ("left", "top", "width", "height")},
        })
    rows = []
    for words in fragments.values():
        top = min(word["top"] for word in words)
        bottom = max(word["top"] + word["height"] for word in words)
        rows.append({"center": (top + bottom) / 2, "height": bottom - top, "words": words})
    lines = []
    for row in sorted(rows, key=lambda item: item["center"]):
        line = min(
            (
                line
                for line in lines
                if abs(row["center"] - line["center"]) < min(row["height"], line["height"]) / 2
            ),
            key=lambda line: abs(row["center"] - line["center"]),
            default=None,
        )
        if line is None:
            lines.append(row)
        else:
            line["words"].extend(row["words"])
    for line in lines:
        line["words"].sort(key=lambda item: item["left"])
        line["text"] = " ".join(word["text"] for word in line["words"])
    return lines


def visible(
    machine,
    pattern,
    timeout=60,
    rotation=0,
    region=None,
    *,
    layout="sparse",
    fallback_layout=None,
    consecutive=1,
    check=None,
):
    """Observe fresh frames with 2x grayscale/threshold Tesseract OCR and retain evidence."""
    page_modes = {"line": "7", "block": "6", "sparse": "11"}
    with machine.nested("waiting for visible text: " + pattern), tempfile.TemporaryDirectory() as directory:
        started = time.monotonic()
        deadline = started + timeout
        if machine.deadline is not None:
            deadline = min(deadline, machine.deadline)
        raw = Path(directory) / "frame.ppm"
        cropped = Path(directory) / "region.ppm"
        prepared = Path(directory) / "text.ppm"
        ocr_cache = {}
        details = {
            "pattern": pattern,
            "region": region,
            "rotation": rotation,
            "layout": layout,
            "fallbackLayout": fallback_layout,
            "consecutive": consecutive,
            "passes": [],
        }
        evidence = Path(machine.out_dir) / ("ocr-" + machine.name + "-" + str(time.monotonic_ns()))

        def retain(status):
            details.update(status=status, seconds=time.monotonic() - started)
            evidence.mkdir(parents=True, exist_ok=True)
            (evidence / "ocr.json").write_text(json.dumps(details, indent=2))
            if raw.exists():
                with (evidence / "frame.png").open("wb") as stream:
                    subprocess.run(
                        ["pnmtopng", str(raw)],
                        stdout=stream,
                        stderr=subprocess.PIPE,
                        timeout=10,
                        check=True,
                    )
            if cropped.exists():
                with (evidence / "region.png").open("wb") as stream:
                    subprocess.run(
                        ["pnmtopng", str(cropped)],
                        stdout=stream,
                        stderr=subprocess.PIPE,
                        timeout=10,
                        check=True,
                    )
            elif (evidence / "frame.png").exists():
                shutil.copyfile(evidence / "frame.png", evidence / "region.png")
            print("OCR evidence:", evidence)

        streak = 0
        try:
            while time.monotonic() < deadline:
                if hasattr(machine, "capture_ppm"):
                    machine.capture_ppm(raw, timeout=remaining(deadline))
                else:
                    png = Path(directory) / "raw.png"
                    machine.screenshot(str(png))
                    with raw.open("wb") as stream:
                        subprocess.run(
                            ["pngtopnm", str(png)],
                            stdout=stream,
                            stderr=subprocess.PIPE,
                            check=True,
                            timeout=remaining(deadline),
                        )
                cropped.unlink(missing_ok=True)
                if region is None and not rotation:
                    source = raw
                else:
                    transform = ["-rotate", str(rotation)] if rotation else []
                    if region is not None:
                        width, height = ppm_dimensions(raw)
                        if rotation % 180:
                            width, height = height, width
                        x, y, w, h = (
                            round(value * extent)
                            for value, extent in zip(region, (width, height, width, height))
                        )
                        transform += ["-crop", f"{w}x{h}+{x}+{y}", "+repage"]
                    subprocess.run(
                        ["magick", str(raw), *transform, str(cropped)],
                        check=True,
                        capture_output=True,
                        timeout=remaining(deadline),
                    )
                    source = cropped
                frame_digest = hashlib.sha256(source.read_bytes()).hexdigest()
                matched = False
                for contrast, options, mode in (
                    ("grayscale", [], layout),
                    ("threshold", ["-threshold", "60%"], fallback_layout or layout),
                ):
                    if time.monotonic() >= deadline:
                        break
                    ocr_start = time.monotonic()
                    page_mode = page_modes[mode]
                    cache_key = (frame_digest, contrast, page_mode)
                    if cache_key in ocr_cache:
                        lines, text = ocr_cache[cache_key]
                        matched = bool(check(lines) if check else re.search(pattern, text))
                        details["passes"].append({
                            "frameSeconds": ocr_start - started,
                            "contrast": contrast,
                            "psm": page_mode,
                            "seconds": 0.0,
                            "cached": True,
                            "status": "matched" if matched else "unmatched",
                            "text": text,
                        })
                        if matched:
                            break
                        continue
                    subprocess.run(
                        ["magick", str(source), "-resize", "200%", "-colorspace", "Gray", *options, str(prepared)],
                        check=True,
                        capture_output=True,
                        timeout=remaining(deadline),
                    )
                    ocr_start = time.monotonic()
                    budget = min(8, remaining(deadline))
                    observation = {
                        "frameSeconds": ocr_start - started,
                        "contrast": contrast,
                        "psm": page_mode,
                    }
                    details["passes"].append(observation)
                    try:
                        result = subprocess.run(
                            ["tesseract", str(prepared), "stdout", "--oem", "1", "--psm", page_mode, "tsv"],
                            check=True,
                            capture_output=True,
                            text=True,
                            timeout=budget,
                            env={**os.environ, "OMP_THREAD_LIMIT": "1"},
                        )
                    except subprocess.TimeoutExpired:
                        observation.update(
                            seconds=time.monotonic() - ocr_start,
                            status="deadline" if time.monotonic() >= deadline else "engine-timeout",
                        )
                        break
                    lines = ocr_lines(result.stdout)
                    text = " ".join(line["text"] for line in lines)
                    ocr_cache[cache_key] = (lines, text)
                    matched = bool(check(lines) if check else re.search(pattern, text))
                    observation.update(
                        seconds=time.monotonic() - ocr_start,
                        status="matched" if matched else "unmatched",
                        text=text,
                        lines=lines,
                    )
                    if matched:
                        break
                streak = streak + 1 if matched else 0
                if streak >= consecutive:
                    retain("matched")
                    return lines
                time.sleep(min(0.3, max(0, deadline - time.monotonic())))
            raise TimeoutError(f"Visible text deadline ({timeout}s): {pattern}")
        except Exception as error:
            details["error"] = str(error)
            if isinstance(error, subprocess.CalledProcessError):
                details.update(returncode=error.returncode, stderr=str(error.stderr))
                status = "command-error"
            elif isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
                status = "deadline" if time.monotonic() >= deadline else "command-timeout"
            else:
                status = "error"
            try:
                retain(status)
            except Exception as collection_error:
                error.add_note("Collecting OCR evidence: " + str(collection_error))
            if status == "deadline":
                raise TimeoutError(f"Visible text deadline ({timeout}s): {pattern}") from error
            raise


def qt_password_focus(machine, pid, deadline):
    started = time.monotonic()
    last = ""
    while time.monotonic() < deadline:
        text = machine.succeed("journalctl -b _PID=" + pid + " --no-pager -o cat", timeout=remaining(deadline))
        changes = [
            line
            for line in text.splitlines()
            if "activeFocusItem" in line and (" -> " in line or " remains " in line)
        ]
        if changes:
            last = re.split(r" -> | remains ", changes[-1])[-1].strip()
            if re.search(r"(?:Password|Text)(?:Field|Input|Edit)", last, re.I):
                return
            if (
                time.monotonic() - started >= 3.0
                and not re.search(r"(?:^|\b)(?:0x0|null|nullptr|QQuickRootItem)\b", last, re.I)
            ):
                return
        elif time.monotonic() - started >= 2.5:
            return
        time.sleep(0.1)
    raise AssertionError("Password control has no active focus: " + last)


def login(machine, *, user="desktop", password="synthetic-fixture-only", screenshot=None):
    """Authenticate through SDDM so the real PAM wallet and systemd user session start."""
    machine.wait_for_unit("display-manager.service")
    machine.wait_for_unit(f"home-manager-{user}.service")
    pid = machine.wait_until_succeeds(
        "pid=$(pgrep -u sddm -n -f sddm-greeter) && "
        'journalctl -b _PID="$pid" --no-pager -o cat | grep -F \'Adding view for\' >/dev/null && '
        'echo "$pid"',
        timeout=60,
    ).strip()
    journal = machine.succeed(f"journalctl -b _PID={pid} --no-pager -o cat", timeout=10)
    if "Fallback to embedded theme" in journal:
        raise AssertionError(f"SDDM greeter {pid} could not display Breeze:\n{journal}")
    visible(machine, rf"(?i)\b{re.escape(user)}\b", timeout=90, region=(0.25, 0.15, 0.5, 0.7), consecutive=2)
    if screenshot is not None:
        machine.screenshot(screenshot)
    deadline = time.monotonic() + 60
    with machine.input_lock, machine.action(deadline):
        qt_password_focus(machine, pid, deadline)
        delay = timedelta(milliseconds=150)
        machine.send_key("ctrl-u", delay=delay)
        machine.send_chars(password, delay=delay)
        machine.send_key("ret", delay=delay)
