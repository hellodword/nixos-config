{ inputs }:
{ hostPkgs, ... }:
let
  violentmonkeyAddonId =
    inputs.reproducible-violentmonkey.lib.violentmonkeyBuildFirefoxXpiAddonArgs.addonId;
  wallpaperImages =
    hostPkgs.runCommand "sway-wallpaper-fixture"
      {
        nativeBuildInputs = [ (hostPkgs.python3.withPackages (p: [ p.pillow ])) ];
      }
      ''
        mkdir -p "$out"
        python3 - "$out" <<'PY'
        import sys
        from pathlib import Path
        from PIL import Image
        root = Path(sys.argv[1])
        Image.new("RGB", (64, 64), (40, 160, 70)).save(root / "personal.png")
        Image.new("RGB", (64, 64), (40, 70, 180)).save(root / "second.jpg")
        Image.new("RGB", (64, 64), (180, 90, 40)).save(root / "209912310000.jpg")
        PY
      '';
  liveContract = inputs.self.checks.${hostPkgs.stdenv.hostPlatform.system}.sandbox.liveContract;
  cliProbe = hostPkgs.writeText "check-cli-namespace.py" ''
    import errno
    import fcntl
    import os
    import subprocess
    import sys
    import time
    from pathlib import Path

    tool, command, public, runtime_canary, *private = sys.argv[1:]

    def find_tool(child):
        deadline = time.monotonic() + 30
        while child.poll() is None and time.monotonic() < deadline:
            descendants = [str(child.pid)]
            while descendants:
                pid = descendants.pop()
                proc = Path("/proc") / pid
                try:
                    if (proc / "exe").readlink().name in (tool, f".{tool}-wrapped"):
                        return proc
                    descendants.extend((proc / "task" / pid / "children").read_text().split())
                except (FileNotFoundError, ProcessLookupError):
                    continue
            time.sleep(0.05)
        raise AssertionError(f"{tool} did not start (exit status {child.poll()})")

    # A full stdout pipe holds even a short-lived CLI at its first write. Inspect
    # the real executable's namespace and mounts, then let the command finish.
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb", buffering=0) as writer:
        capacity = fcntl.fcntl(write_fd, fcntl.F_GETPIPE_SZ)
        writer.write(b" " * capacity)
        with subprocess.Popen(["sh", "-c", command], stdin=subprocess.DEVNULL, stdout=writer) as child:
            writer.close()
            try:
                proc = find_tool(child)
                assert not (proc / "ns/user").samefile("/proc/self/ns/user"), tool
                root = proc / "root"
                assert not (root / runtime_canary.lstrip("/")).exists(), (tool, runtime_canary)
                for path in private:
                    inside = root / path.lstrip("/")
                    if tool == "bat":
                        assert inside.read_bytes() == Path(path).read_bytes(), (tool, path)
                    else:
                        assert not inside.exists() or inside.samefile("/dev/null"), (tool, path)
                visible = root / public.lstrip("/")
                if tool in ("qrencode", "nix-locate"):
                    assert not visible.exists(), (tool, public)
                else:
                    assert visible.read_text() == "workspace-canary", (tool, public)
                if tool == "bat":
                    assert not (proc / "ns/net").samefile("/proc/self/ns/net"), tool
                    try:
                        with visible.open("r+b"):
                            raise AssertionError(f"{tool} has write access to {public}")
                    except OSError as exc:
                        assert exc.errno == errno.EROFS, exc
            finally:
                output = reader.read()
            assert child.wait() == 0 and len(output) > capacity, tool
            if tool == "bat":
                for path in (public, *private):
                    assert Path(path).read_bytes() in output[capacity:], (tool, path)
  '';
in
{
  name = "sway-desktop";
  enableOCR = true;
  globalTimeout = 1800;
  qemu.forceAccel = true;
  node.pkgsReadOnly = false;
  node.specialArgs = { inherit inputs; };
  nodes.sway =
    {
      config,
      pkgs,
      lib,
      ...
    }:
    let
      locker = import ../../nix/desktop-lock.nix { inherit pkgs; };
      python = pkgs.python3.withPackages (p: [ p.selenium ]);
      wallpaper = import ../../nix/wallpaper.nix { inherit pkgs; };
      tls = import (pkgs.path + "/nixos/tests/nginx/proxyprotocol/snakeoil-certs.nix");
      leaf = tls."*.test.nix";
    in
    {
      imports = [
        (import ./sway-common.nix { scenario = "sway"; })
        ../../modules/services/android.nix
      ];
      virtualisation = {
        memorySize = 3072;
        qemu.options = [
          "-cpu host"
          "-vga none -device virtio-gpu-pci,xres=1920,yres=1080"
        ];
        emptyDiskImages = [ 1024 ];
      };
      # The shortcut and swayidle both invoke desktop-lock with the guest's swaylock.
      nixpkgs.overlays = [
        (_: prev: {
          swaylock = prev.writeShellScriptBin "swaylock" ''
            exec ${prev.swaylock}/bin/swaylock --ready-fd 3 "$@" 3>"$XDG_RUNTIME_DIR/swaylock-ready"
          '';
        })
      ];
      systemd.user.services.swayidle.serviceConfig.ExecStart =
        lib.mkForce "${pkgs.swayidle}/bin/swayidle -w timeout 10 '${locker}/bin/desktop-lock' lock '${locker}/bin/desktop-lock' before-sleep '${locker}/bin/desktop-lock'";
      programs.firejail.enable = true;
      home-manager.users.desktop.site.apps.firefoxOnly = true;
      site.android.adb.enable = true;
      environment.etc."site-test/firejail-profiles.json".source =
        pkgs.writeText "firejail-profiles.json" (
          builtins.toJSON config.home-manager.users.desktop.site.sandbox.firejailProfiles
        );
      environment.systemPackages = [
        pkgs.glib
        pkgs.xdg-utils
        pkgs.pipewire
        pkgs.geckodriver
        (pkgs.writeShellScriptBin "firefox-e2e" ''
          export PYTHONPATH=${inputs.infra.lib.testing.testingDir}''${PYTHONPATH:+:$PYTHONPATH}
          exec ${python}/bin/python3 ${./firefox.py} "$@"
        '')
      ];
      networking.hosts."127.0.0.1" = [ "wallpaper.test.nix" ];
      systemd.services.application-website = {
        wantedBy = [ "multi-user.target" ];
        serviceConfig = {
          DynamicUser = true;
          ExecStart = "${pkgs.python3}/bin/python3 ${../fixtures/website.py} ${leaf.cert} ${leaf.key} ${wallpaperImages}/209912310000.jpg";
        };
      };
      systemd.user.services.site-wallpaper-fetch = {
        environment.SSL_CERT_FILE = "${tls.ca.cert}";
        serviceConfig = {
          ExecStartPre = [
            "${pkgs.coreutils}/bin/test ! -e %h/.config"
            "${pkgs.coreutils}/bin/test ! -e /persist%h"
          ];
          ExecStart = lib.mkForce "${wallpaper}/bin/site-wallpaper fetch --feed https://wallpaper.test.nix:8766/HPImageArchive.aspx";
        };
      };
    };
  testScript = ''
    import json
    import re
    import runpy
    import shlex
    import subprocess
    import tempfile
    import time
    from datetime import timedelta
    from pathlib import Path


    key_delay = timedelta(milliseconds=150)
    gui = runpy.run_path("${inputs.infra.lib.testing.guiPy}")
    runtime = runpy.run_path("${inputs.infra.lib.testing.runtimePy}")
    visible, login = gui["visible"], gui["login"]
    power_menu = runpy.run_path("${./power_menu.py}")

    def user(machine, command, timeout=60):
        return machine.succeed(machine.session_query(command), timeout=timedelta(seconds=timeout + 10))

    def observed(predicate, timeout=30):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)
        return True

    def user_probe(machine, command, feature):
        status, output = machine.execute(machine.session_query(command), timeout=60)
        assert status in (0, 1), (command, status, output)
        return checks.expect(status == 0, feature, (command, output))

    def present(machine, command):
        status, output = machine.execute(command, timeout=10)
        assert status in (0, 1), (command, status, output)
        return status == 0

    def wait_for_user_units(machine, *units):
        checks = [f"systemctl --user is-active {shlex.quote(unit)}" for unit in units]
        machine.wait_until_succeeds(machine.session_query(" && ".join(checks)), timeout=60)

    def waybar_invocation(machine):
        state = user(machine, "systemctl --user show waybar.service -p ActiveState --value").strip()
        if not checks.expect(state == "active", "waybar", state):
            return None
        invocation = user(machine, "systemctl --user show waybar.service -p InvocationID --value").strip()
        assert re.fullmatch(r"[0-9a-f]{32}", invocation) and int(invocation, 16), invocation
        return invocation

    def process(name):
        return "pgrep -u 1000 -f " + shlex.quote(r"^([^ ]*/)?\.?" + re.escape(name) + r"(-wrapped)?( |$)")

    lock_ready = "/run/user/1000/swaylock-ready"

    def unlock(machine, screenshot, timeout):
        with machine.input_lock:
            machine.wait_until_succeeds(
                f"test -s {lock_ready} && " + process("swaylock") + " && "
                + machine.session_query("swaymsg -t get_tree | jq -e '[.. | objects | select(.focused? == true and .type? != \"workspace\")] | length == 0'"),
                timeout=timeout,
            )
            machine.screenshot(screenshot)
            machine.send_key("ctrl-u", delay=key_delay)
            machine.send_chars("synthetic-fixture-only", delay=key_delay)
            machine.succeed(process("swaylock"))
            machine.send_key("ret", delay=key_delay)
            machine.wait_until_fails(process("swaylock"), timeout=30)

    layout_query = '[.[] | select(.active) | {key: .name, value: {active, scale, rect, current_mode, transform}}] | from_entries'

    def display_layout(machine):
        return json.loads(user(machine, "swaymsg -t get_outputs | jq " + shlex.quote(layout_query)))

    def bar_pixels(machine, raw, rows=1):
        machine.capture_ppm(raw)
        width, height = gui["ppm_dimensions"](raw)
        pixels = subprocess.check_output(["magick", str(raw), "-crop", f"{width}x{rows}+0+3", "-depth", "8", "RGB:-"], timeout=10)
        assert len(pixels) == width * rows * 3
        return width, height, pixels

    def exercise_workspace_move(machine, primary):
        def expect_workspaces(left):
            expected = {primary: [left, True], "HEADLESS-1": [1, False]}
            query = '[.[] | select(.visible) | {key: .output, value: [.num, .focused]}] | from_entries'
            command = "swaymsg -t get_workspaces | jq " + shlex.quote(query)
            return checks.expect(observed(lambda: json.loads(user(machine, command)) == expected), "workspaces", expected)

        for number in (1, 3, 4):
            user(
                machine,
                f"swaymsg workspace number {number} && systemd-run --user --collect --unit=workspace-test-{number} "
                f"kitty --title Workspace-{number} sleep infinity",
            )
            focused = f'.. | objects | select(.focused? == true and .name == "Workspace-{number}")'
            machine.wait_until_succeeds(
                machine.session_query("swaymsg -t get_tree | jq -e " + shlex.quote(focused)), timeout=timedelta(seconds=30),
            )

        machine.send_key("meta_l-1")
        machine.send_key("meta_l-ctrl-right")

        # QMP absolute pointer coordinates span both logical outputs.
        layout = display_layout(machine)
        rects = [output["rect"] for output in layout.values()]
        width = max(rect["x"] + rect["width"] for rect in rects)
        height = max(rect["y"] + rect["height"] for rect in rects)
        primary_rect = layout[primary]["rect"]
        machine.move_pointer(primary_rect["width"] // 2, primary_rect["height"] // 2, width, height)

        frames = {n: Path(machine.out_dir) / f"workspace-{n}.ppm" for n in (3, 4)}
        deadline = time.monotonic() + 10

        def workspace_row(number):
            machine.send_key(f"meta_l-{number}")
            if not expect_workspaces(number):
                return None
            previous = None
            while True:
                # Sample the left end of the primary bar, away from the title and monitors.
                screen_width, _, pixels = bar_pixels(machine, frames[number])
                row = [pixels[3 * x : 3 * x + 3] for x in range(screen_width // 4)]
                if row == previous:
                    return row
                previous = row
                if not checks.expect(time.monotonic() < deadline, "highlight", f"Workspace {number} buttons did not settle"):
                    return None
                time.sleep(0.1)

        # The two buttons exchange their active and inactive backgrounds.
        while True:
            three = workspace_row(3)
            if three is None:
                return
            four = workspace_row(4)
            if four is None:
                return
            changes = {}
            for x, colors in enumerate(zip(three, four, strict=True)):
                if colors[0] != colors[1]:
                    changes.setdefault(colors, []).append(x)
            candidates = [
                left for colors, left in changes.items()
                if (right := changes.get(colors[::-1])) and left[0] < left[-1] < right[0] < right[-1]
            ]
            if candidates:
                button = max(candidates, key=len)
                break
            if not checks.expect(time.monotonic() < deadline, "highlight", "No highlight exchange between workspaces 3 and 4"):
                return

        center = button[len(button) // 2]
        machine.click(center, 12, width, height)
        expect_workspaces(3)
        machine.send_key("meta_l-4")
        expect_workspaces(4)
        for frame in frames.values():
            frame.unlink()

    def eye_position(machine, color, rows=1):
        with tempfile.TemporaryDirectory() as temporary:
            width, height, pixels = bar_pixels(machine, Path(temporary) / "eye.ppm", rows)
        for y in range(rows):
            row = pixels[y * width * 3 : (y + 1) * width * 3]
            if color in row:
                positions = [x for x in range(width) if row[3 * x : 3 * x + 3] == color]
                if positions:
                    return positions[len(positions) // 2], y + 12, width, height
        return None

    def click_eye(machine, position, expected):
        machine.click(*position)
        x, _, _, _ = position
        with tempfile.TemporaryDirectory() as temporary:
            raw = Path(temporary) / "eye.ppm"
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                machine.capture_ppm(raw)
                pixel = subprocess.check_output(
                    ["magick", str(raw), "-crop", f"1x1+{x}+3", "-depth", "8", "RGB:-"],
                    timeout=10,
                )
                assert len(pixel) == 3
                if pixel == expected:
                    return
                time.sleep(0.1)
            checks.expect(False, "indicator", (expected, pixel))

    def exercise_locking(machine):
        off, on = bytes.fromhex("2d3436"), bytes.fromhex("ecf0f1")
        position = eye_position(machine, off)
        marked = not checks.expect(position is not None, "indicator", "idle button background")
        if marked:
            # Keep the running bar intact. Launch the same configuration with only
            # the button background marked, so both clicks use Waybar's inhibitor.
            style = '@import url("file:///home/desktop/.config/waybar/style.css");\nwindow#waybar #idle_inhibitor { background: #fa02c1; }'
            user(machine, "printf %s " + shlex.quote(style) + " > $XDG_RUNTIME_DIR/indicator.css && "
                 "systemd-run --user --collect --unit=waybar-locator ${hostPkgs.waybar}/bin/waybar "
                 "-c ~/.config/waybar/config -s $XDG_RUNTIME_DIR/indicator.css")
            marker = bytes.fromhex("fa02c1")
            assert observed(lambda: eye_position(machine, marker, 96) is not None), "Waybar idle button unavailable"
            position = eye_position(machine, marker, 96)
        assert position is not None
        machine.succeed(f"rm -f {lock_ready}")
        machine.resume_idle()
        user(machine, "systemctl --user is-active swayidle.service")
        if marked:
            machine.click(*position)
        else:
            click_eye(machine, position, on)
        machine.sleep(14)
        machine.fail(process("swaylock"))
        machine.succeed(f"test ! -s {lock_ready}")
        machine.send_key("meta_l-semicolon", delay=key_delay)
        unlock(machine, "sway-manual-lock", timeout=30)
        machine.succeed(f"rm {lock_ready}")
        if marked:
            button = eye_position(machine, marker, 96)
            assert button is not None, "Waybar idle button disappeared"
            machine.click(*button)
        else:
            click_eye(machine, eye_position(machine, on) or position, off)
        machine.move_pointer(960, 540, 1920, 1080)
        machine.send_key("ctrl", delay=key_delay)
        unlock(machine, "sway-idle-lock", timeout=25)
        machine.inhibit_idle()
        if marked:
            user(machine, "systemctl --user stop waybar-locator.service")

    def wallpaper_visible(machine, name):
        path = "~/.local/state/site-wallpaper/current"
        selected = Path(user(machine, f"if test -f {path}; then cat {path}; fi").strip()).name
        checks.expect(selected == name, "rotation", (name, selected))
        expected = {
            "personal.png": (40, 160, 70),
            "second.jpg": (40, 70, 180),
            "209912310000.jpg": (180, 90, 40),
        }.get(name)
        assert expected is not None, name
        user(machine, "swaymsg workspace 9")
        with tempfile.TemporaryDirectory() as temporary:
            raw = Path(temporary) / "background.ppm"
            deadline = time.monotonic() + 20
            while True:
                machine.capture_ppm(raw)
                width, height = gui["ppm_dimensions"](raw)
                pixel = subprocess.check_output(
                    ["magick", str(raw), "-crop", f"1x1+{width // 3}+{height // 2}", "-depth", "8", "RGB:-"],
                    timeout=10,
                )
                assert len(pixel) == 3
                if all(abs(a - b) < 5 for a, b in zip(pixel, expected)):
                    break
                if not checks.expect(time.monotonic() < deadline, "wallpaper", (name, selected, list(pixel))):
                    break
                time.sleep(0.2)
        user(machine, "swaymsg workspace 1")

    def power_workloads(machine):
        machine.succeed(
            "systemd-run --unit=vm-workload --property=User=nobody ${hostPkgs.qemu}/bin/qemu-system-x86_64 -machine none -display none -nodefaults -S"
        )
        machine.wait_for_unit("vm-workload.service")
        power_menu["blocked"](machine, user, visible, "Reboot", "QEMU", shortcut=True)
        machine.succeed("systemctl stop vm-workload.service")
        machine.succeed("systemd-run --unit=backup-prerequisite --no-block --property=Type=oneshot sleep 600")
        machine.succeed(
            "systemd-run --unit=site-backup-fixture-backup --no-block --property=After=backup-prerequisite.service --property=Type=oneshot sleep 600"
        )
        power_menu["blocked"](machine, user, visible, "Power off", "site-backup-fixture-backup", shortcut=True)
        machine.succeed("systemctl stop backup-prerequisite.service")
        machine.wait_until_succeeds(
            "systemctl show site-backup-fixture-backup.service -p MainPID --value | grep -v '^0$'",
            timeout=30,
        )
        power_menu["blocked"](machine, user, visible, "Reboot", "site-backup-fixture-backup", shortcut=True)
        machine.succeed("systemctl stop site-backup-fixture-backup.service")

    def input_json(machine, name, value):
        path = "/home/desktop/application-workspace/" + name
        machine.succeed(
            "printf '%s' "
            + shlex.quote(json.dumps(value, ensure_ascii=False))
            + " > "
            + path
            + ".pending && mv "
            + path
            + ".pending "
            + path,
            timeout=10,
        )

    def input_screenshot(machine, name):
        try:
            machine.screenshot(machine.name + "-" + name)
        except subprocess.CalledProcessError as error:
            if error.cmd[0] != "pnmtopng" or error.returncode != 1:
                raise
            checks.expect(False, "screenshot", (name, error.stderr))

    def input_actions(machine, actions, window, request_id=None, observe=None):
        started = time.monotonic()
        deadline = started + 90
        events = []
        phase = "focus"
        last = None

        def event(stage, **details):
            nonlocal phase
            phase = stage
            record = {"id": request_id, "phase": stage, "seconds": time.monotonic() - started, **details}
            events.append(record)
            if request_id:
                input_json(machine, "input-progress.json", record)

        def received(index, stage):
            nonlocal last
            event(stage, action=index)
            while time.monotonic() < deadline:
                if observe:
                    last = observe(stage)
                else:
                    status, text = machine.execute(
                        "cat /home/desktop/application-workspace/input-observed.json",
                        timeout=gui["remaining"](deadline),
                    )
                    last = json.loads(text) if status == 0 else None
                    if last and last.get("id") == request_id and last.get("error"):
                        raise AssertionError(last["error"])
                    if last and (last.get("id"), last.get("action"), last.get("phase")) != (request_id, index, stage):
                        last = None
                if last and last.get("ready"):
                    event(stage + "-received", observed=last)
                    return
                time.sleep(0.1)
            raise AssertionError(f"Input {stage} timed out: {last!r}")

        with machine.input_lock:
            try:
                with machine.action(deadline):
                    while time.monotonic() < deadline:
                        focused: str = gui["focused_window"](machine, machine.session_query, deadline)
                        last = focused
                        if re.search(window, focused, re.I):
                            break
                        time.sleep(0.1)
                    else:
                        raise AssertionError(f"Window focus timed out: {last!r}")
                    event("focused", window=last)
                    for index, action in enumerate(actions):
                        if "powerGuard" in action:
                            assert action["powerGuard"] == "Firefox", action
                            guarded = power_menu["blocked"](machine, user, visible, "Log out", "Firefox", allow_confirmation=True)
                            checks.expect(guarded, "logout", "Firefox")
                        elif "pinyin" in action:
                            event("activating", action=index)
                            state = gui["input_method"](machine, machine.session_query, True, deadline)
                            event("activated", **state)
                            machine.send_chars(action["pinyin"], delay=key_delay)
                            if observe is None:
                                received(index, "preedit")
                            if "candidateScreenshot" in action:
                                input_screenshot(machine, action["candidateScreenshot"])
                            machine.send_chars(" ", delay=key_delay)
                            received(index, "committed")
                            event("deactivating")
                            state = gui["input_method"](machine, machine.session_query, False, deadline)
                            event("deactivated", **state)
                        else:
                            event("english", action=index)
                            gui["input_method"](machine, machine.session_query, False, deadline)
                            machine.send_chars(action["text"], delay=key_delay)
                    event("complete")
                    return True
            except Exception as error:
                failed_phase = phase
                details = {"observed": last}
                with machine.action(time.monotonic() + 60):
                    runtime["collect_failure"](
                        error,
                        [
                            (
                                machine,
                                "input-context",
                                machine.session_query(
                                    "busctl --user call org.fcitx.Fcitx5 /controller org.fcitx.Fcitx.Controller1 DebugInfo"
                                ),
                            ),
                            (machine, "input-journal", "journalctl _UID=1000 -n 60 --no-pager"),
                        ],
                        [machine],
                    )
                try:
                    event("error", error=f"Input {failed_phase}: {error}", **details)
                except Exception as reporting_error:
                    error.add_note("Publishing input failure: " + str(reporting_error))
                    raise error
                if request_id:
                    return False
                raise
            finally:
                destination = Path(machine.out_dir) / (
                    machine.name + "-input-" + (request_id or str(time.monotonic_ns())) + ".json"
                )
                destination.write_text(json.dumps(events, ensure_ascii=False, indent=2))

    def exercise_launchers(machine):
        with machine.input_lock:
            machine.send_key("meta_l-d", delay=key_delay)
            power_menu["ready"](machine, visible, "drun")
            machine.send_chars("private", delay=key_delay)
            power_menu["ready"](machine, visible, "drun", typed="private", unique=True)
            machine.send_key("esc", delay=key_delay)
            machine.wait_until_fails(r"pgrep -u 1000 -f '^([^ ]*/)?\.?rofi(-wrapped)?( |$)'", timeout=15)

            machine.send_key("meta_l-d", delay=key_delay)
            power_menu["ready"](machine, visible, "drun")
            machine.send_chars("kitty", delay=key_delay)
            power_menu["ready"](machine, visible, "drun", typed="kitty", unique=True)
            machine.send_key("ret", delay=key_delay)

        # The marker exists while reading and stays empty until capture has finished.
        capture = [
            "result=~/application-workspace/terminal-ready",
            'fail() { rc=$?; echo "$1 (exit $rc)" > "$result"; exit "$rc"; }',
            ': > "$result"',
            "IFS= read -r -n 2 value || fail read",
            "printf '%s\\n' \"$value\" > ~/application-workspace/terminal.txt || fail write",
            'echo ok > "$result"',
        ]
        user(machine, "printf '%s\\n' " + shlex.join(capture) + " > /tmp/kitty-capture")
        focused_kitty = (
            'first(.. | objects | select(.focused? == true) | '
            'select(((.app_id // .window_properties.class // "") | ascii_downcase) == "kitty") | .pid)'
        )
        machine.wait_until_succeeds(
            machine.session_query(
                "kitty_pid=$(swaymsg -t get_tree | jq -e " + shlex.quote(focused_kitty) + ") && "
                'shell_pid=$(ps --ppid "$kitty_pid" -o pid=,tpgid=,state=,comm= | '
                "awk '$1 == $2 && $3 == \"S\" && $4 == \"bash\" {print $1}') && "
                'test -n "$shell_pid" && ! pgrep -P "$shell_pid"'
            ),
            timeout=60,
        )
        input_screenshot(machine, "kitty-prompt")
        input_actions(machine, [{"text": "sh /tmp/kitty-capture\n"}], "kitty")
        machine.wait_until_succeeds("test -f /home/desktop/application-workspace/terminal-ready", timeout=30)

        def terminal_received(_stage):
            result = machine.succeed("cat /home/desktop/application-workspace/terminal-ready", timeout=10)
            if not result:
                return {"ready": False}
            assert result == "ok\n", f"Kitty capture failed at {result.strip()}"
            status, text = machine.execute("cat /home/desktop/application-workspace/terminal.txt", timeout=10)
            assert status == 0 and text == "你好\n", f"Unexpected Kitty capture: {status}, {text!r}"
            return {"ready": True, "text": text}

        input_actions(machine, [{"pinyin": "nihao"}], "kitty", observe=terminal_received)
        machine.wait_until_succeeds("grep -Fx '你好' /home/desktop/application-workspace/terminal.txt", timeout=30)
        with machine.input_lock:
            machine.send_chars("exit\n", delay=key_delay)
            machine.wait_until_fails(process("kitty"), timeout=30)
            machine.send_key("meta_l-shift-d", delay=key_delay)
            if not checks.expect(observed(lambda: present(machine, process("rofi"))), "launcher", "run shortcut"):
                return
            panel = power_menu["ready"](machine, visible, "run")
            prompt = next(line["text"] for line in panel if re.match(r"^run:?\s", line["text"], re.I))
            user(machine, "printf '%s\\n' 'printf launched > ~/application-workspace/rofi-command.txt; sleep 2' > /tmp/rofi-launch")
            command = "kitty --title Rofi-command sh /tmp/rofi-launch"
            try:
                user(
                    machine,
                    "systemd-run --user --collect --unit=rofi-command-clipboard --property=Type=forking desktop-copy "
                    + shlex.quote(command),
                )
                def clipboard_ready():
                    status, content = machine.execute(machine.session_query("wl-paste --no-newline"), timeout=10)
                    assert status in (0, 1), status
                    return status == 0 and content == command

                if not checks.expect(observed(clipboard_ready, timeout=10), "launcher", "clipboard"):
                    machine.send_key("esc", delay=key_delay)
                    return
                machine.send_key("ctrl-v", delay=key_delay)
                pasted = r"run:?\s+" + re.escape(command) + r"[\[\]|]?\s*\d+\s*/\s*\d+\s*\|?"
                deadline = time.monotonic() + 10

                def command_visible(lines):
                    return any(re.fullmatch(pasted, line["text"]) for line in lines)

                while True:
                    # Both OCR passes share a frame. Confirm an unchanged prompt
                    # only with a capture started after the paste deadline.
                    started = time.monotonic()
                    lines = visible(machine, pasted, region=power_menu["REGION"], check=lambda lines:
                                    command_visible(lines) or any(line["text"] == prompt for line in lines))
                    if command_visible(lines) or started >= deadline:
                        break
                if not checks.expect(command_visible(lines), "launcher", lines):
                    machine.send_key("esc", delay=key_delay)
                    return
                machine.send_key("ctrl-ret", delay=key_delay)
                launched = "test -f /home/desktop/application-workspace/rofi-command.txt"
                if checks.expect(observed(lambda: present(machine, launched)), "launcher", command):
                    checks.expect(machine.succeed("cat /home/desktop/application-workspace/rofi-command.txt") == "launched",
                                  "launcher", command)
                elif present(machine, process("rofi")):
                    machine.send_key("esc", delay=key_delay)
            finally:
                user(machine, "systemctl --user stop rofi-command-clipboard.service")
        machine.wait_until_fails(process("kitty"), timeout=30)

    def exercise_sway_session(machine):
        user_probe(
            machine,
            "gdbus call --session --dest org.freedesktop.portal.Desktop "
            "--object-path /org/freedesktop/portal/desktop "
            "--method org.freedesktop.DBus.Properties.Get org.freedesktop.portal.Settings version",
            "portal",
        )
        for mime in ("application/pdf", "text/html"):
            association = user(machine, f"xdg-mime query default {mime}").strip()
            checks.expect(association == "firefox.desktop", "associations", (mime, association))

        user(machine, "timeout 20 pw-cli info 0")
        wait_for_user_units(machine, "pipewire.service", "wireplumber.service")

        wallpaper_visible(machine, "personal.png")
        user_probe(machine, "systemctl --user start site-wallpaper.service", "rotation")
        wallpaper_visible(machine, "second.jpg")
        user(machine, "swaymsg reload")
        wallpaper_visible(machine, "second.jpg")

        user(machine, "test -d ~/.config && test -d /persist$HOME && systemctl --user start site-wallpaper-fetch.service")
        fetch = json.loads(user(machine, "cat ~/.local/state/site-wallpaper/fetch.json"))
        assert fetch["result"] == "new", fetch
        user(machine, "cmp ${wallpaperImages}/209912310000.jpg ~/Pictures/wallpaper/209912310000.jpg")
        wallpaper_visible(machine, "209912310000.jpg")

        primary = json.loads(user(machine, "swaymsg -t get_outputs"))[0]["name"]
        kanshi_cfg = (
            f"profile single {{\n  output {primary} mode 1920x1080 position 0,0 scale 1.0\n}}\n"
            f"profile dual {{\n  output {primary} mode 1920x1080 position 0,0 scale 1.0\n"
            "  output HEADLESS-1 position 1920,0 scale 1.5\n}\n"
        )
        user(machine, "printf '%s' " + shlex.quote(kanshi_cfg) + " > ~/.config/kanshi/config")
        user_probe(machine, "kanshictl reload", "displays")
        saved_single = display_layout(machine)
        waybar_before_hotplug = waybar_invocation(machine)
        user(machine, "swaymsg create_output")
        def dual_layout():
            output = display_layout(machine).get("HEADLESS-1")
            return output is not None and output["scale"] == 1.5 and output["rect"]["x"] == 1920

        checks.expect(observed(dual_layout), "displays", "dual layout")
        if checks.expect({primary, "HEADLESS-1"} <= display_layout(machine).keys(), "workspaces", "dual outputs"):
            exercise_workspace_move(machine, primary)
        user(machine, "swaymsg output HEADLESS-1 unplug")
        checks.expect(observed(lambda: display_layout(machine) == saved_single), "displays", "single layout")
        user(machine, "swaymsg workspace number 1 && systemctl --user stop 'workspace-test-*.service'")
        machine.wait_until_fails(process("kitty"), timeout=timedelta(seconds=30))

        user(machine, "systemctl --user stop mako.service")
        machine.wait_until_fails(process("mako"), timeout=30)
        user(machine, "notify-send --expire-time=0 --app-name=Desktop-check 'Desktop ready' '中文通知 · Session services ready'")
        owner = (
            user(
                machine,
                "busctl --user call org.freedesktop.DBus /org/freedesktop/DBus org.freedesktop.DBus GetConnectionUnixProcessID s org.freedesktop.Notifications",
            )
            .strip()
            .split()[1]
        )
        assert owner in machine.succeed(process("mako")).splitlines(), owner
        visible(machine, "Desktop ready", timeout=30)
        machine.screenshot("sway-notification")
        user(machine, "makoctl dismiss -a")

        user(machine, "swaymsg exec 'desktop-shot screen copy'")
        machine.wait_until_succeeds(
            machine.session_query("wl-paste --type image/png > /run/user/1000/screenshot.png"),
            timeout=30,
        )
        machine.succeed("test $(od -An -tx1 -N8 /run/user/1000/screenshot.png | tr -d ' \\n') = 89504e470d0a1a0a")
        screenshots = "find ~/Pictures -maxdepth 1 -type f -name '*.png'"
        before = set(user(machine, screenshots).splitlines())
        user(machine, "desktop-shot screen save")
        [saved] = set(user(machine, screenshots).splitlines()) - before
        user(machine, f"${hostPkgs.imagemagick}/bin/magick png:{shlex.quote(saved)} null:")

        exercise_locking(machine)
        checks.expect(waybar_invocation(machine) == waybar_before_hotplug, "waybar", "hotplug or locking")

        power_workloads(machine)
        exercise_launchers(machine)

    def exercise_adb(machine, hidden):
        unit = "adb-server.service"
        state_query = f"systemctl --user show {unit} --property=ActiveState --value"

        def adb(command, expected):
            output = user(machine, f"cd ~ && adb {command}")
            state = user(machine, state_query).strip()
            assert state in ("active", "inactive"), state
            if not checks.expect(state == expected, "adb", (command, state)):
                if expected == "active":
                    user(machine, "test -e ~/.android || systemd-tmpfiles --user --create --prefix=$HOME/.android")
                    user(machine, f"systemctl --user start {unit}")
                else:
                    user(machine, f"systemctl --user stop {unit}")
                assert user(machine, state_query).strip() == expected
            return output

        user(machine, f'cd ~ && systemctl --user start {unit} && test "$(stat -c %a .android)" = 700')
        adb("kill-server", "inactive")
        state_mount = machine.succeed("systemd-escape --path --suffix=mount /home/desktop/.android").strip()
        machine.succeed(f"systemctl stop {state_mount}")
        try:
            user(machine, "cd ~ && rm -rf -- .android && test ! -e .android")
            devices = adb("devices", "active")
            checks.expect("List of devices attached" in devices.splitlines(), "adb", "devices")
            user(
                machine,
                f'systemctl --user is-active {unit} && test "$(stat -c %a ~/.android)" = 700 && '
                'test -s ~/.android/adbkey && test "$(stat -c %a ~/.android/adbkey)" = 600',
            )
            pid = int(user(machine, f"systemctl --user show {unit} --property=MainPID --value"))
            assert pid > 1, pid
            root = f"/proc/{pid}/root"
            key = "/home/desktop/.android/adbkey"
            machine.succeed(f"test {root}{key} -ef {key}")
            for path in hidden:
                machine.succeed(f"test ! -e {root}{path}")
        finally:
            try:
                adb("kill-server", "inactive")
            finally:
                machine.succeed(f"systemctl start {state_mount}")

    def exercise_sandboxes(machine):
        user(machine, "test $(id -u) -ne 0 && "
             "PATH=${hostPkgs.gitMinimal}/bin:${hostPkgs.util-linux}/bin:$PATH "
             "${hostPkgs.python3}/bin/python3 ${../integration/bwrap_sandbox.py} --live-namespaces ${liveContract}")
        home = "/home/desktop"
        repo = home + "/dev/workspace/sandbox-fixture"
        public = repo + "/ordinary.txt"
        persist = "/persist/firejail-canary.txt"
        ssh = home + "/.ssh/sandbox-canary"
        backup = home + "/backups/sandbox-canary"
        gnupg = "/run/user/1000/gnupg/sandbox-canary"
        private = [persist, ssh, backup, repo + "/.secrets/canary", repo + "/keys.txt"]
        machine.succeed(f"printf firejail-persist-canary > {persist} && chmod 0644 {persist}")
        user(
            machine,
            f"git init -q {repo} && mkdir -p ~/.ssh ~/backups ~/Documents ~/Downloads ~/share "
            f"/run/user/1000/gnupg {repo}/.secrets && "
            f"printf workspace-canary > {public}",
        )
        for path in [*private[1:], gnupg]:
            user(machine, f"printf private-canary > {path}")
        for path in [*private, gnupg, public]:
            user(machine, f"test -s {path} && test -r {path}")

        firefox_exe = user(machine, 'realpath -e -- "$(command -v firefox)"').strip()
        launch = user(machine, f"sed -n '/^exec /p' {shlex.quote(firefox_exe)}")
        argv = shlex.split(launch)
        assert argv[:2] == ["exec", "/run/wrappers/bin/firejail"], launch
        (firefox_profile,) = [arg for arg in argv if arg.startswith("--profile=")]
        user(
            machine,
            "${hostPkgs.python3}/bin/python3 -c "
            + shlex.quote(
                "import json, pathlib, subprocess\n"
                "profiles = json.loads(pathlib.Path('/etc/site-test/firejail-profiles.json').read_text())\n"
                f"assert {firefox_profile!r} == '--profile=' + profiles['firefox'], ({firefox_profile!r}, profiles['firefox'])\n"
                "for name, profile in sorted(profiles.items()):\n"
                "    result = subprocess.run(\n"
                "        ['/run/wrappers/bin/firejail', '--quiet', f'--profile={profile}', '--',\n"
                f"         '${hostPkgs.coreutils}/bin/test', '!', '-r', '/persist', '-a', '!', '-x', '/persist', '-a', '!', '-e', {persist!r}],\n"
                "        capture_output=True, text=True,\n"
                "    )\n"
                "    assert result.returncode == 0, (name, result.returncode, result.stdout, result.stderr)\n"
            ),
        )

        user(
            machine,
            "grep -qi arkenfox ~/.config/mozilla/firefox/default/user.js && "
            "! grep -Eq '^[[:space:]]*user_pref\\(\"privacy\\.clearOnShutdown' ~/.config/mozilla/firefox/default/user.js",
        )
        user(
            machine,
            "${hostPkgs.python3}/bin/python3 -c "
            + shlex.quote(
                "import json, pathlib, sys, zipfile\n"
                "ext_dir = pathlib.Path.home() / '.config/mozilla/firefox/default/extensions'\n"
                "addon_id = sys.argv[1]\n"
                "with zipfile.ZipFile(ext_dir / (addon_id + '.xpi')) as zf:\n"
                "    manifest = json.loads(zf.read('manifest.json'))\n"
                "settings = manifest.get('browser_specific_settings', manifest.get('applications', {}))\n"
                'assert "violentmonkey" in manifest.get("name", "").lower() or '
                'settings.get("gecko", {}).get("id") == addon_id, manifest\n'
            ) + " " + shlex.quote(${builtins.toJSON violentmonkeyAddonId}),
        )

        original_localtime = machine.succeed("readlink /etc/localtime").strip()
        try:
            machine.succeed("ln -sfn /etc/zoneinfo/Asia/Tokyo /etc/localtime")
            xpcshell_expr = (
                "const sb = Cu.Sandbox(Services.scriptSecurityManager.getSystemPrincipal(), { wantGlobalProperties: [] }); "
                'print(Cu.evalInSandbox("JSON.stringify([Intl.DateTimeFormat().resolvedOptions().timeZone, new Date(Date.UTC(2026, 0, 15)).getTimezoneOffset()])", sb)); '
                "quit(0);"
            )
            tokyo_out = user(machine, f"firefox --xpcshell -e {shlex.quote(xpcshell_expr)} 2>/dev/null").strip().splitlines()[-1]
            assert json.loads(tokyo_out) == ["Asia/Tokyo", -540], tokyo_out
            london_out = user(machine, f"TZ=Europe/London firefox --xpcshell -e {shlex.quote(xpcshell_expr)} 2>/dev/null").strip().splitlines()[-1]
            assert json.loads(london_out) == ["Europe/London", 0], london_out
        finally:
            machine.succeed(f"ln -sfn {shlex.quote(original_localtime)} /etc/localtime")

        for tool, args in (
            ("rg", ["workspace-canary", "ordinary.txt"]),
            ("fd", ["ordinary.txt"]),
            ("bat", ["--paging=never", "--style=plain", "ordinary.txt", *private]),
            ("7z", ["i"]),
            ("sqlite3", [":memory:", "select 1"]),
            ("qrencode", ["sandbox-fixture"]),
            ("nix-locate", ["--version"]),
        ):
            command = machine.session_query(f"cd {repo} && exec " + shlex.join([tool, *args]))
            machine.succeed(
                shlex.join(["${hostPkgs.python3}/bin/python3", "${cliProbe}", tool, command, public, gnupg, *private]),
                timeout=60,
            )
        pager = user(machine, f"cd {repo} && TERM=xterm-kitty ${hostPkgs.python3}/bin/python3 ${../integration/bwrap_sandbox.py} --bat-pager")
        checks.expect(json.loads(pager), "pager")
        exercise_adb(machine, [home + "/.ssh", home + "/dev", persist, gnupg])

    def exercise_firefox(machine):
        root = "/home/desktop/application-workspace"
        result_file = root + "/artifacts/firefox-result.json"
        unit = "firefox-e2e"
        started = machine.succeed("date +%s", timeout=10).strip()
        user(
            machine,
            "rm -f "
            + " ".join(root + "/input-" + name + ".json" for name in ("request", "observed", "progress"))
            + " "
            + root
            + "/input-complete "
            + result_file,
        )

        def completed(raw_result):
            receipt = json.loads(raw_result)
            if receipt.get("result") != "passed":
                raise AssertionError("firefox failed: " + json.dumps(receipt.get("failure") or receipt, ensure_ascii=False))
            checks.expect(receipt["outcome"]["screenshot"], "screenshot", "firefox.png")

        poll_script = (
            "${hostPkgs.python3}/bin/python3 -c "
            + shlex.quote(
                "import json, pathlib, subprocess\n"
                f"res_p = pathlib.Path({result_file!r})\n"
                f"req_p = pathlib.Path({(root + '/input-request.json')!r})\n"
                "def read_opt(p):\n"
                "    try:\n"
                "        return p.read_text()\n"
                "    except FileNotFoundError:\n"
                "        return None\n"
                "res_txt = read_opt(res_p)\n"
                "active = True\n"
                "req = None\n"
                "if res_txt is None:\n"
                f"    proc = subprocess.run(['systemctl', '--user', 'is-active', {unit + '.service'!r}], capture_output=True, text=True)\n"
                "    active = proc.returncode == 0\n"
                "    state = proc.stdout.strip()\n"
                "    if not active:\n"
                "        res_txt = read_opt(res_p)\n"
                "    else:\n"
                "        raw_req = read_opt(req_p)\n"
                "        if raw_req is not None:\n"
                "            req = json.loads(raw_req)\n"
                "else:\n"
                "    state = 'done'\n"
                "print(json.dumps({'result': res_txt, 'active': active, 'state': state, 'request': req}))\n"
            )
        )

        try:
            machine.succeed(
                machine.session_command(
                    f"systemd-run --user --collect --property=RemainAfterExit=yes --property=TimeoutStopSec=15s --property=RuntimeMaxSec=360s --unit={unit} firefox-e2e",
                    timeout=60,
                ),
                timeout=timedelta(seconds=70),
            )
            deadline = time.monotonic() + 300
            handled = None
            while time.monotonic() < deadline:
                poll_out = machine.succeed(machine.session_query(poll_script), timeout=min(30, max(1, deadline - time.monotonic())))
                snapshot = json.loads(poll_out)
                if snapshot["result"] is not None:
                    completed(snapshot["result"])
                    return
                if not snapshot["active"]:
                    status, result = machine.execute("test -f " + result_file + " && cat " + result_file, timeout=10)
                    if status == 0:
                        completed(result)
                        return
                    raise AssertionError("firefox stopped before producing its result: " + snapshot["state"])
                request = snapshot["request"]
                if request is not None and request["id"] != handled:
                    if input_actions(machine, request["actions"], request["window"], request_id=request["id"]):
                        machine.succeed(
                            "printf '%s' "
                            + shlex.quote(request["id"])
                            + " > "
                            + root
                            + "/input-complete.pending; mv "
                            + root
                            + "/input-complete.pending "
                            + root
                            + "/input-complete",
                            timeout=10,
                        )
                    handled = request["id"]
                time.sleep(0.5)
            raise AssertionError("firefox workflow timed out")
        except Exception as error:
            try:
                status, state = machine.execute("cat " + root + "/artifacts/firefox-state.json", timeout=10)
                if status == 0:
                    error.add_note("Firefox state: " + state)
            except Exception as capture_error:
                error.add_note("Reading Firefox state: " + str(capture_error))
            runtime["collect_failure"](
                error,
                [
                    (machine, unit + "-journal", "journalctl -b --no-pager -o short-precise --since=@" + started + " _UID=1000 + COREDUMP_UID=1000"),
                    (machine, unit + "-processes", "ps -u desktop -o pid,ppid,stat,etimes,cgroup,args"),
                ],
                [machine],
            )
            raise
        finally:
            with runtime["cleanup_step"]("Firefox cleanup"):
                status, loaded = machine.execute(
                    machine.session_query(f"systemctl --user show {unit}.service -p LoadState --value"),
                    timeout=10,
                )
                if loaded.strip() != "not-found":
                    assert status == 0, "Reading Firefox unit: " + loaded
                    user(machine, f"systemctl --user stop {unit}.service", timeout=30)

    machine = gui["Desktop"](sway)
    try:
        machine.start()
        machine.wait_for_unit("persist.mount")
        machine.wait_for_unit("home-manager-desktop.service")
        machine.wait_for_unit("application-website.service")
        checks.expect(present(machine, "test -d /run/current-system/sw/share/icons/breeze_cursors/cursors"), "cursor")
        machine.succeed(
            "test \"$(cat /proc/sys/kernel/io_uring_disabled)\" = 1 && "
            "test \"$(cat /run/secrets/vm-smoke)\" = synthetic-sops-ready && "
            "/run/wrappers/bin/sudo --version | grep -qi sudo-rs"
        )
        machine.succeed("install -d -o desktop -g desktop /home/desktop/Pictures/wallpaper /home/desktop/.local/state/site-wallpaper")
        machine.succeed("install -o desktop -g desktop ${wallpaperImages}/personal.png /home/desktop/Pictures/wallpaper/personal.png")
        machine.succeed("install -o desktop -g desktop ${wallpaperImages}/second.jpg /home/desktop/Pictures/wallpaper/second.jpg")
        machine.succeed(
            "runuser -u desktop -- sh -c 'printf %s /home/desktop/Pictures/wallpaper/personal.png > ~/.local/state/site-wallpaper/current'"
        )

        login(machine, screenshot="sddm-" + machine.name)
        machine.wait_until_succeeds(process("sway"), timeout=180)
        gui["wait_for_session"](machine, "sway", machine.session_command)
        wait_for_user_units(machine, "graphical-session.target", "site-sway.target")
        machine.inhibit_idle()
        for unit, feature in (("desktop-health.timer", "health"), ("waybar.service", "waybar"), ("kanshi.service", "displays")):
            command = f"systemctl --user show {unit} -p ActiveState --value"
            checks.expect(observed(lambda query=command: user(machine, query).strip() == "active", timeout=60), feature, unit)
        with tempfile.TemporaryDirectory() as directory:
            raw = Path(directory) / "resolution.ppm"
            machine.capture_ppm(raw)
            assert gui["ppm_dimensions"](raw) == (1920, 1080), "Sway tests require a 1920x1080 desktop"

        user(machine, "fcitx5-remote -c; mkdir -p ~/application-workspace/artifacts")
        user_probe(
            machine,
            "busctl --user call org.fcitx.Fcitx5 /controller org.fcitx.Fcitx.Controller1 "
            "SetConfig sv fcitx://config/addon/classicui 'a{sv}' 2 Theme s catppuccin-mocha-pink DarkTheme s catppuccin-mocha-pink",
            "theme",
        )
        user(machine, "busctl --user call org.fcitx.Fcitx5 /controller org.fcitx.Fcitx.Controller1 Save")

        for name, action in (
            ("sway-session", lambda: exercise_sway_session(machine)),
            ("sandbox-probes", lambda: exercise_sandboxes(machine)),
            ("firefox", lambda: exercise_firefox(machine)),
        ):
            with subtest(machine.name + ": " + name):
                action()
                machine.screenshot(machine.name + "-" + name)
    except Exception as error:
        runtime["collect_failure"](
            error,
            [
                (machine, "session", "journalctl -b _UID=1000 -n 100 --no-pager"),
                (machine, "idle", machine.session_query("systemctl --user status swayidle")),
                (machine, "workspaces", machine.session_query("swaymsg -t get_workspaces")),
            ],
            [machine],
        )
        raise
    finally:
        if machine.booted and machine.connected:
            with runtime["cleanup_step"]("idle control"):
                machine.resume_idle()
            with runtime["cleanup_step"]("evidence"):
                machine.copy_from_machine("/home/desktop/application-workspace/artifacts", "sway-artifacts-" + machine.name)
        with runtime["cleanup_step"]("shutdown"):
            machine.shutdown()
  '';
}
