{ inputs }:
{ hostPkgs, ... }:
let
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
  name = "desktop-applications";
  enableOCR = true;
  globalTimeout = 1800;
  qemu.forceAccel = true;
  node.pkgsReadOnly = false;
  node.specialArgs = { inherit inputs; };
  nodes.sway =
    { pkgs, ... }:
    let
      python = pkgs.python3.withPackages (p: [
        p.playwright
        p.selenium
      ]);
    in
    {
      imports = [
        (import ./background.nix { scenario = "applications"; })
        ../fixtures/vm-sops.nix
        ../../profiles/laptop/persistence.nix
        ../../modules/core/home.nix
        ../../modules/core/cli.nix
        ../../modules/network/connections.nix
        ../../modules/desktop/workstation.nix
        ../../modules/desktop/apps.nix
        ../../modules/desktop/fonts.nix
        ../../modules/desktop/productivity.nix
        ../../modules/services/android.nix
        ../../modules/services/containers.nix
      ];
      _module.args.userName = "desktop";
      time.timeZone = "America/New_York";
      boot.kernelPackages = pkgs.linuxPackages_6_18;
      virtualisation = {
        memorySize = 6144;
        cores = 2;
        diskSize = 4096;
        qemu.options = [
          "-cpu host"
          "-vga none -device virtio-gpu-pci,xres=1920,yres=1080"
        ];
        emptyDiskImages = [ 8192 ];
        fileSystems."/persist" = {
          device = "/dev/vdb";
          fsType = "ext4";
          autoFormat = true;
          neededForBoot = true;
        };
      };
      home-manager.users.desktop.home.stateVersion = "22.11";
      users.users.desktop = {
        isNormalUser = true;
        uid = 1000;
        password = "synthetic-fixture-only";
      };
      site = {
        desktop.enable = true;
        apps.enable = true;
        productivity.enable = true;
        cli.enable = true;
        android.adb.enable = true;
        containers.enable = true;
      };
      services.displayManager.sddm.settings.Users.MaximumUid = 1000;
      hardware.graphics.enable = true;
      environment.variables = {
        WLR_RENDERER = "pixman";
        LIBGL_ALWAYS_SOFTWARE = "1";
      };
      environment.systemPackages = [
        pkgs.jq
        pkgs.curl
        pkgs.geckodriver
        (pkgs.writeShellScriptBin "application-e2e" ''
          export PYTHONPATH="${inputs.infra.lib.testing.testingDir}''${PYTHONPATH:+:$PYTHONPATH}"
          exec ${python}/bin/python3 ${./applications.py} "$@"
        '')
      ];
      environment.etc."application-fixtures/container.tar.gz".source =
        import ../fixtures/applications/container.nix
          { inherit pkgs; };
      systemd.services.application-website = {
        wantedBy = [ "multi-user.target" ];
        serviceConfig = {
          DynamicUser = true;
          ExecStart = "${pkgs.python3}/bin/python3 ${../fixtures/applications/website.py}";
        };
      };
    };
  testScript = ''
    import json
    import re
    import runpy
    import shlex
    import tempfile
    import sys
    import time
    import traceback
    import uuid
    from datetime import timedelta
    from pathlib import Path


    key_delay = timedelta(milliseconds=150)
    gui = runpy.run_path("${inputs.infra.lib.testing.guiPy}")
    runtime = runpy.run_path("${inputs.infra.lib.testing.runtimePy}")
    visible, login = gui["visible"], gui["login"]
    power_menu = runpy.run_path("${./power_menu.py}")

    def user(machine, command, timeout=60):
        return machine.succeed(machine.session_query(command), timeout=timedelta(seconds=timeout + 10))

    def input_json(machine, name, value):
        path = "/home/desktop/application-workspace/" + name
        machine.succeed("printf '%s' " + shlex.quote(json.dumps(value, ensure_ascii=False))
                        + " > " + path + ".pending && mv " + path + ".pending " + path, timeout=10)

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
                        "cat /home/desktop/application-workspace/input-observed.json", timeout=gui["remaining"](deadline))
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
                            power_menu["blocked"](machine, user, visible, "Log out", action["powerGuard"])
                        elif "pinyin" in action:
                            event("activating", action=index)
                            state = gui["input_method"](machine, machine.session_query, True, deadline)
                            event("activated", **state)
                            machine.send_chars(action["pinyin"], delay=key_delay)
                            if observe is None:
                                received(index, "preedit")
                            if "candidateScreenshot" in action:
                                machine.screenshot(machine.name + "-" + action["candidateScreenshot"])
                            machine.send_chars(" ", delay=key_delay)
                            received(index, "committed")
                            event("deactivating")
                            state = gui["input_method"](machine, machine.session_query, False, deadline)
                            event("deactivated", **state)
                        else:
                            event("english", action=index)
                            gui["input_method"](machine, machine.session_query, False, deadline)
                            if "key" in action:
                                machine.send_key(action["key"], delay=key_delay)
                            else:
                                machine.send_chars(action["text"], delay=key_delay)
                    event("complete")
                    return True
            except Exception as error:
                failed_phase = phase
                details = {"observed": last}
                with machine.action(time.monotonic() + 60):
                    runtime["collect_failure"](error, [
                        (machine, "input-context", machine.session_query("busctl --user call org.fcitx.Fcitx5 /controller org.fcitx.Fcitx.Controller1 DebugInfo")),
                        (machine, "input-journal", "journalctl _UID=1000 -n 60 --no-pager"),
                    ], [machine])
                try:
                    event("error", error=f"Input {failed_phase}: {error}", **details)
                except Exception as reporting_error:
                    error.add_note("Publishing input failure: " + str(reporting_error))
                    raise error
                if request_id:
                    return False
                raise
            finally:
                destination = Path(machine.out_dir) / (machine.name + "-input-" + (request_id or str(time.monotonic_ns())) + ".json")
                destination.write_text(json.dumps(events, ensure_ascii=False, indent=2))

    cleanup_failures: dict[str, str] = {}

    def exercise_application(machine, application, full=False):
        root = "/home/desktop/application-workspace"
        execution = application + "-" + uuid.uuid4().hex
        exit_file = root + "/artifacts/" + execution + ".json"
        unit = "application-" + execution
        started = machine.succeed("date +%s", timeout=10).strip()
        user(machine, "rm -f " + " ".join(root + "/input-" + name + ".json" for name in ("request", "observed", "progress")) + " " + root + "/input-complete")
        command = "application-e2e " + application + (" --full" if full else "") + "; result=$?; printf "
        command += shlex.quote('{"id":"' + execution + '","status":%s}\n') + ' "$result" > ' + exit_file + ".pending; mv " + exit_file + ".pending " + exit_file

        def completed(result):
            receipt = json.loads(result)
            assert receipt["id"] == execution, "Application result belongs to another execution: " + result
            if receipt["status"]:
                status, state = machine.execute("cat " + root + "/artifacts/" + application + "-state.json", timeout=10)
                detail = json.loads(state).get("failure") if status == 0 else None
                raise AssertionError(application + " failed: " + json.dumps(detail or receipt, ensure_ascii=False))

        poll_script = (
            "${hostPkgs.python3}/bin/python3 -c "
            + shlex.quote(
                "import json, pathlib, subprocess\n"
                f"exit_p = pathlib.Path({exit_file!r})\n"
                f"req_p = pathlib.Path({(root + '/input-request.json')!r})\n"
                "def read_opt(p):\n"
                "    try:\n"
                "        return p.read_text()\n"
                "    except FileNotFoundError:\n"
                "        return None\n"
                "exit_txt = read_opt(exit_p)\n"
                "active = True\n"
                "req = None\n"
                "if exit_txt is None:\n"
                f"    proc = subprocess.run(['systemctl', '--user', 'is-active', {unit + '.service'!r}], capture_output=True, text=True)\n"
                "    active = proc.returncode == 0\n"
                "    state = proc.stdout.strip()\n"
                "    if not active:\n"
                "        exit_txt = read_opt(exit_p)\n"
                "    else:\n"
                "        raw_req = read_opt(req_p)\n"
                "        if raw_req is not None:\n"
                "            req = json.loads(raw_req)\n"
                "else:\n"
                "    state = 'done'\n"
                "print(json.dumps({'exit': exit_txt, 'active': active, 'state': state, 'request': req}))\n"
            )
        )

        try:
            machine.succeed(
                machine.session_command(
                    "systemd-run --user --collect --property=RemainAfterExit=yes --property=TimeoutStopSec=15s --property=RuntimeMaxSec=660s --unit="
                    + unit
                    + " sh -c "
                    + shlex.quote(command),
                    timeout=60,
                ),
                timeout=timedelta(seconds=70),
            )
            deadline = time.monotonic() + 600
            handled = None
            while time.monotonic() < deadline:
                poll_out = machine.succeed(machine.session_query(poll_script), timeout=min(30, max(1, deadline - time.monotonic())))
                snapshot = json.loads(poll_out)
                if snapshot["exit"] is not None:
                    completed(snapshot["exit"])
                    return
                if not snapshot["active"]:
                    status, result = machine.execute("test -f " + exit_file + " && cat " + exit_file, timeout=10)
                    if status == 0:
                        completed(result)
                        return
                    raise AssertionError(application + " stopped before producing its result: " + snapshot["state"])
                request = snapshot["request"]
                if request is not None and request["id"] != handled:
                    if input_actions(machine, request["actions"], request["window"], request_id=request["id"]):
                        machine.succeed("printf '%s' " + shlex.quote(request["id"]) + " > " + root + "/input-complete.pending; mv " + root + "/input-complete.pending " + root + "/input-complete", timeout=10)
                    handled = request["id"]
                time.sleep(0.5)
            raise AssertionError(application + " workflow timed out")
        except Exception as error:
            try:
                status, state = machine.execute("cat " + root + "/artifacts/" + application + "-state.json", timeout=10)
                if status == 0:
                    error.add_note("Application state: " + state)
                    print(state)
            except Exception as capture_error:
                error.add_note("Reading application state: " + str(capture_error))
            # Electron can move into a desktop scope; coredumps use a system service.
            runtime["collect_failure"](error, [
                (machine, execution + "-journal", "journalctl -b --no-pager -o short-precise --since=@" + started + " _UID=1000 + COREDUMP_UID=1000"),
                (machine, execution + "-core", "coredumpctl --no-pager --since=@" + started + " info COREDUMP_UID=1000"),
                (machine, execution + "-kernel", "journalctl -b -k --no-pager --since=@" + started),
                (machine, execution + "-processes", "ps -u desktop -o pid,ppid,stat,etimes,cgroup,args"),
            ])
            try:
                machine.screenshot(machine.name + "-" + execution + "-failure", timeout=20)
            except Exception as capture_error:
                error.add_note("Application screenshot: " + str(capture_error))
            raise
        finally:
            original = sys.exception()
            try:
                print("Cleaning application execution " + execution, flush=True)
                units = [unit + ".service"]
                status, state = machine.execute("cat " + root + "/artifacts/" + application + "-state.json", timeout=10)
                gui_unit = json.loads(state).get("guiUnit") if status == 0 else None
                if gui_unit and gui_unit not in units:
                    units.insert(0, gui_unit)
                for name in units:
                    status, loaded = machine.execute(machine.session_query("systemctl --user show " + shlex.quote(name) + " -p LoadState --value"), timeout=10)
                    if loaded.strip() != "not-found":
                        assert status == 0, "Reading application unit: " + loaded
                        user(machine, "systemctl --user stop " + shlex.quote(name), timeout=30)
                if full:
                    # The container may exist even when Code never reported attachment.
                    label = shlex.quote("label=devcontainer.local_folder=" + root + "/project")
                    containers = user(machine, "docker ps -q --filter " + label, timeout=10).split()
                    if containers:
                        user(machine, "docker stop " + " ".join(containers), timeout=45)
                    assert not user(machine, "docker ps -q --filter " + label, timeout=10).strip(), "Development container is still running"
            except Exception as error:
                cleanup_failures[machine.name] = str(error)
                if original is not None:
                    original.add_note("Application cleanup: " + str(error))
                else:
                    raise

    def exercise_launchers(machine):
        with machine.input_lock:
            for query in ("incognito", "private"):
                machine.send_key("meta_l-d", delay=key_delay)
                power_menu["ready"](machine, visible, "drun")
                machine.send_chars(query, delay=key_delay)
                power_menu["ready"](machine, visible, "drun", typed=query, unique=True)
                machine.send_key("esc", delay=key_delay)
                machine.wait_until_fails(r"pgrep -u 1000 -f '^([^ ]*/)?\.?rofi(-wrapped)?( |$)'", timeout=15)
            machine.send_key("meta_l-d", delay=key_delay)
            power_menu["ready"](machine, visible, "drun")
            machine.send_chars("kitty", delay=key_delay)
            power_menu["ready"](machine, visible, "drun", typed="kitty", unique=True)
            machine.send_key("ret", delay=key_delay)
        capture = [
            "printf ready > ~/application-workspace/terminal-ready",
            "IFS= read -r -n 2 value",
            "printf '%s\\n' \"$value\" > ~/application-workspace/terminal.txt",
        ]
        user(machine, "printf '%s\\n' " + shlex.join(capture) + " > /tmp/kitty-capture")
        focused_kitty = (
            'first(.. | objects | select(.focused? == true) | '
            'select(((.app_id // .window_properties.class // "") | ascii_downcase) == "kitty") | .pid)'
        )
        machine.wait_until_succeeds(machine.session_query(
            "kitty_pid=$(swaymsg -t get_tree | jq -e " + shlex.quote(focused_kitty) + ") && "
            'shell_pid=$(ps --ppid "$kitty_pid" -o pid=,tpgid=,state=,comm= | '
            "awk '$1 == $2 && $3 == \"S\" && $4 == \"bash\" {print $1}') && "
            'test -n "$shell_pid" && ! pgrep -P "$shell_pid"'
        ), timeout=60)
        machine.screenshot(machine.name + "-kitty-prompt")
        input_actions(machine, [{"text": "sh /tmp/kitty-capture\n"}], "kitty")
        machine.wait_until_succeeds("test -f /home/desktop/application-workspace/terminal-ready", timeout=30)
        def terminal_received(stage):
            status, text = machine.execute("cat /home/desktop/application-workspace/terminal.txt", timeout=10)
            return {"ready": status == 0 and text == "你好\n", "text": text}
        input_actions(machine, [{"pinyin": "nihao"}], "kitty", observe=terminal_received)
        machine.wait_until_succeeds("grep -Fx '你好' /home/desktop/application-workspace/terminal.txt", timeout=30)
        with machine.input_lock:
            machine.send_chars("exit\n", delay=key_delay)
            machine.send_key("meta_l-shift-d", delay=key_delay)
            power_menu["ready"](machine, visible, "run")
            user(machine, "printf '%s\\n' 'printf launched > ~/application-workspace/rofi-command.txt; sleep 2' > /tmp/rofi-launch")
            # Keep the whole command visible in Rofi's input row.
            command = "kitty --title Rofi-command sh /tmp/rofi-launch"
            # Keep the clipboard owner alive until Rofi consumes the command.
            try:
                user(machine, "systemd-run --user --collect --unit=rofi-command-clipboard --property=Type=forking desktop-copy " + shlex.quote(command))
                machine.wait_until_succeeds(
                    machine.session_query('test "$(wl-paste --no-newline)" = ' + shlex.quote(command)), timeout=10)
                machine.send_key("ctrl-v", delay=key_delay)
                visible(machine, r"run:?\s+" + re.escape(command), region=power_menu["REGION"])
                machine.send_key("ctrl-ret", delay=key_delay)
                machine.wait_until_succeeds("grep -Fx launched /home/desktop/application-workspace/rofi-command.txt", timeout=30)
            finally:
                user(machine, "systemctl --user stop rofi-command-clipboard.service")

    def exercise_adb(machine, hidden):
        unit = "adb-server.service"
        user(machine, f'cd ~ && systemctl --user start {unit} && test "$(stat -c %a .android)" = 700 && adb kill-server')
        # The laptop persists .android with a bind mount. The underlying home supplies the missing-directory case.
        state_mount = machine.succeed("systemd-escape --path --suffix=mount /home/desktop/.android").strip()
        machine.succeed(f"systemctl stop {state_mount}")
        try:
            devices = user(machine, "cd ~ && rm -rf -- .android && test ! -e .android && adb devices")
            assert "List of devices attached" in devices.splitlines(), devices
            user(machine, f'systemctl --user is-active {unit} && test "$(stat -c %a ~/.android)" = 700 && '
                 'test -s ~/.android/adbkey && test "$(stat -c %a ~/.android/adbkey)" = 600')
            pid = int(user(machine, f"systemctl --user show {unit} --property=MainPID --value"))
            assert pid > 1, pid
            root = f"/proc/{pid}/root"
            key = "/home/desktop/.android/adbkey"
            machine.succeed(f"test {root}{key} -ef {key}")
            for path in hidden:
                machine.succeed(f"test ! -e {root}{path}")
        finally:
            try:
                user(machine, "adb kill-server")
            finally:
                machine.succeed(f"systemctl start {state_mount}")
        assert user(machine, f"systemctl --user show {unit} --property=ActiveState --value").strip() == "inactive"

    def exercise_firejail(machine):
        home = "/home/desktop"
        repo = home + "/dev/workspace/sandbox-fixture"
        public = repo + "/ordinary.txt"
        persist = "/persist/firejail-canary.txt"
        ssh = home + "/.ssh/sandbox-canary"
        backup = home + "/backups/sandbox-canary"
        gnupg = "/run/user/1000/gnupg/sandbox-canary"
        private = [persist, ssh, backup, repo + "/.secrets/canary", repo + "/keys.txt"]
        machine.succeed(f"printf firejail-persist-canary > {persist} && chmod 0644 {persist}")
        user(machine, f"git init -q {repo} && mkdir -p ~/.ssh ~/backups ~/Documents ~/Downloads ~/share "
             f"/run/user/1000/gnupg {repo}/.secrets && "
             f"printf workspace-canary > {public}")
        for path in [*private[1:], gnupg]:
            user(machine, f"printf private-canary > {path}")
        for path in [*private, gnupg, public]:
            user(machine, f"test -s {path} && test -r {path}")

        profiles = {}
        executables = {}
        kdeconnect = ("kdeconnectd", "kdeconnect-app", "kdeconnect-cli", "kdeconnect-indicator")
        remmina = ("remmina", "remmina-file-wrapper")
        for wrapped in ("firefox", "feh", "libreoffice", "soffice", *remmina, *kdeconnect):
            executables[wrapped] = user(machine, f'realpath -e -- "$(command -v {wrapped})"').strip()
            launch = user(machine, f"sed -n '/^exec /p' {shlex.quote(executables[wrapped])}")
            argv = shlex.split(launch)
            assert argv[:2] == ["exec", "/run/wrappers/bin/firejail"], (wrapped, launch)
            profiles[wrapped], = [arg for arg in argv if arg.startswith("--profile=")]
        assert profiles["soffice"] == profiles["libreoffice"]
        assert profiles["remmina-file-wrapper"] == profiles["remmina"]
        assert all(profiles[name] == profiles["kdeconnectd"] for name in kdeconnect), profiles
        for entry, *entry_binaries in (
            ("etc/xdg/autostart/org.kde.kdeconnect.daemon.desktop", "kdeconnectd"),
            ("share/dbus-1/services/org.kde.kdeconnect.service", "kdeconnectd"),
            ("share/applications/org.kde.kdeconnect.app.desktop", "kdeconnect-app"),
            ("share/applications/org.kde.kdeconnect.nonplasma.desktop", "kdeconnect-indicator"),
            ("share/applications/startcenter.desktop", "libreoffice"),
            ("share/applications/writer.desktop", "libreoffice"),
            ("share/applications/org.remmina.Remmina.desktop", *remmina),
            ("share/applications/org.remmina.Remmina-file.desktop", *remmina),
        ):
            lines = user(machine, f"sed -n 's/^Exec=//p' /etc/profiles/per-user/desktop/{entry}").splitlines()
            assert lines, f"Missing Exec= in {entry}"
            targets = {shlex.split(line)[0] for line in lines}
            resolved = user(machine, shlex.join(["realpath", "-e", "--", *sorted(targets)])).splitlines()
            assert set(resolved) == {executables[name] for name in entry_binaries}, (entry, targets)

        common = f"test ! -e {persist} && test ! -e {ssh} && test ! -e {backup} && test ! -e {gnupg}"
        host_net = user(machine, "readlink /proc/self/ns/net").strip()
        # Read this process's interfaces and routes directly. LibreOffice's
        # socket policy can deny the netlink calls made by ip route.
        offline = (f"test \"$(readlink /proc/self/ns/net)\" != {shlex.quote(host_net)} && "
                   "awk 'END { exit !(NR == 3 && $1 == \"lo:\") }' /proc/net/dev && "
                   "awk 'END { exit (NR != 1) }' /proc/net/route")
        for wrapped, check in (
            ("firefox", f"test ! -e {persist}"),
            ("remmina", f'test "$(cat {ssh})" = private-canary && ! ( : >> {ssh} ) 2>/dev/null && '
             f"test ! -e {persist} && test ! -e {backup} && "
             "printf writable > ~/Downloads/remmina-canary && rm ~/Downloads/remmina-canary"),
            # Firejail masks a blacklisted regular file with an unreadable file.
            ("libreoffice", f"{common} && test -r {public} && test ! -e {repo}/.secrets/canary && "
             f"test ! -r {repo}/keys.txt && ! touch {repo}/ro-canary 2>/dev/null && "
             "touch ~/Documents/lo-rw-canary ~/share/lo-rw-canary && "
             f"rm -f ~/Documents/lo-rw-canary ~/share/lo-rw-canary && {offline}"),
            ("kdeconnectd", f"{common} && test ! -e {public} && "
             "touch ~/Downloads/kde-rw-canary ~/share/kde-rw-canary && "
             "rm -f ~/Downloads/kde-rw-canary ~/share/kde-rw-canary"),
        ):
            user(machine, shlex.join(["/run/wrappers/bin/firejail", "--quiet", profiles[wrapped], "--", "sh", "-ec", check]))
        user(machine, "feh --version >/dev/null")
        user(machine, "libreoffice --version >/dev/null")
        user(machine, "kdeconnect-cli --version >/dev/null")
        version = user(machine, "remmina --version")
        assert re.search(r"(?i)remmina[^\n]*\d+\.\d+", version), version
        user(
            machine,
            "mkdir -p ~/.gemini/antigravity-cli/brain/session && "
            "printf '%s' 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=' | "
            "base64 -d | tee ~/.gemini/antigravity-cli/brain/session/sample.png > ~/.gemini/antigravity-cli/outside.png && "
            "feh --list ~/.gemini/antigravity-cli/brain/session/sample.png >/dev/null && "
            "! feh --list ~/.gemini/antigravity-cli/outside.png >/dev/null 2>&1",
        )
        original_localtime = machine.succeed("readlink /etc/localtime").strip()
        try:
            machine.succeed("ln -sfn /etc/zoneinfo/Asia/Tokyo /etc/localtime")
            xpcshell_expr = (
                'const sb = Cu.Sandbox(Services.scriptSecurityManager.getSystemPrincipal(), { wantGlobalProperties: [] }); '
                'print(Cu.evalInSandbox("JSON.stringify([Intl.DateTimeFormat().resolvedOptions().timeZone, new Date(Date.UTC(2026, 0, 15)).getTimezoneOffset()])", sb)); '
                'quit(0);'
            )
            tokyo_out = user(machine, f"firefox --xpcshell -e {shlex.quote(xpcshell_expr)} 2>/dev/null").strip().splitlines()[-1]
            assert json.loads(tokyo_out) == ["Asia/Tokyo", -540], tokyo_out
            london_out = user(machine, f"TZ=Europe/London firefox --xpcshell -e {shlex.quote(xpcshell_expr)} 2>/dev/null").strip().splitlines()[-1]
            assert json.loads(london_out) == ["Europe/London", 0], london_out
        finally:
            machine.succeed(f"ln -sfn {shlex.quote(original_localtime)} /etc/localtime")

        for tool, args in (
            ("rg", ["workspace-canary", "ordinary.txt"]), ("fd", ["ordinary.txt"]),
            ("bat", ["--paging=never", "--style=plain", "ordinary.txt", *private]),
            ("7z", ["i"]), ("sqlite3", [":memory:", "select 1"]),
            ("qrencode", ["sandbox-fixture"]), ("nix-locate", ["--version"]),
        ):
            command = machine.session_query(f"cd {repo} && exec " + shlex.join([tool, *args]))
            machine.succeed(shlex.join(["${hostPkgs.python3}/bin/python3", "${cliProbe}", tool, command, public, gnupg, *private]), timeout=60)
        user(machine, f"cd {repo} && TERM=xterm-kitty ${hostPkgs.python3}/bin/python3 ${../integration/bwrap_sandbox.py} --bat-pager")
        exercise_adb(machine, [home + "/.ssh", home + "/dev", persist, gnupg])

    failures = []
    outcomes = []
    machine = gui["Desktop"](sway)
    try:
        machine.start()
        login(machine)
        machine.wait_for_unit("home-manager-desktop.service")
        machine.succeed(
            "test \"$(cat /proc/sys/kernel/io_uring_disabled)\" = 1 && "
            "test \"$(cat /run/secrets/vm-smoke)\" = synthetic-sops-ready && "
            "/run/wrappers/bin/sudo --version | grep -qi sudo-rs"
        )
        machine.wait_for_unit("docker.service")
        machine.succeed(
            "systemd-run --no-block --unit=preload-devcontainer-fixture "
            "--property=Type=oneshot --property=RemainAfterExit=yes "
            "--property=Nice=19 --property=IOSchedulingClass=idle "
            "docker load -i /etc/application-fixtures/container.tar.gz"
        )
        gui["wait_for_session"](machine, "sway", machine.session_command)
        user(machine, "fcitx5-remote -c; mkdir -p ~/application-workspace/artifacts")
        user(machine, "busctl --user call org.fcitx.Fcitx5 /controller org.fcitx.Fcitx.Controller1 SetConfig sv fcitx://config/addon/classicui 'a{sv}' 2 Theme s catppuccin-mocha-pink DarkTheme s catppuccin-mocha-pink")
        user(machine, "busctl --user call org.fcitx.Fcitx5 /controller org.fcitx.Fcitx.Controller1 Save")
        machine.wait_until_succeeds(machine.session_query("busctl --user status org.freedesktop.secrets"), timeout=60)
        with tempfile.TemporaryDirectory() as directory:
            raw = Path(directory) / "resolution.ppm"
            machine.capture_ppm(raw)
            assert gui["ppm_dimensions"](raw) == (1920, 1080), "Application tests require a 1920x1080 desktop"
        # Hold native idle inhibition while keyboard workflows are active.
        machine.inhibit_idle()
        # A scheduled break takes keyboard focus from the application under test.
        machine.wait_until_succeeds(machine.session_query("busctl --user status io.github.slgobinath.SafeEyes"), timeout=60)
        user(machine, "safeeyes --disable")

        def run_vscode():
            machine.wait_until_succeeds(
                'state=$(systemctl show preload-devcontainer-fixture.service -p ActiveState -p SubState -p ExecMainStatus) && '
                'printf "%s\\n" "$state" | grep -Fx "ActiveState=active" && '
                'printf "%s\\n" "$state" | grep -Fx "SubState=exited" && '
                'printf "%s\\n" "$state" | grep -Fx "ExecMainStatus=0"',
                timeout=300,
            )
            exercise_application(machine, "vscode", full=True)

        blocked = None
        for name, action in (
            ("firejail", lambda: exercise_firejail(machine)),
            ("rofi-kitty", lambda: exercise_launchers(machine)),
            ("firefox", lambda: exercise_application(machine, "firefox")),
            ("vscode", run_vscode),
        ):
            if blocked:
                outcomes.append({"session": machine.name, "application": name, "result": "not-run", "reason": blocked})
                continue
            try:
                with subtest(machine.name + ": " + name):
                    action()
                    machine.screenshot(machine.name + "-" + name)
                outcomes.append({"session": machine.name, "application": name, "result": "passed"})
            except Exception as error:
                failures.append((machine.name, name, str(error)))
                outcomes.append({"session": machine.name, "application": name, "result": "failed", "error": str(error), "notes": getattr(error, "__notes__", [])})
                traceback.print_exc()
                if name == "rofi-kitty":
                    runtime["collect_failure"](error, [
                        (machine, "launchers", "journalctl -b _UID=1000 -n 100 --no-pager"),
                    ], [machine])
                    blocked = "Desktop launcher setup failed: " + str(error)
                elif machine.name in cleanup_failures:
                    blocked = "Application cleanup failed: " + cleanup_failures[machine.name]
            finally:
                machine.execute("pkill -u 1000 -x rofi", timeout=10)
    except Exception as error:
        failures.append((machine.name, "session", str(error)))
        outcomes.append({"session": machine.name, "result": "failed", "error": str(error), "remainingApplications": "not-run"})
        traceback.print_exc()
        runtime["collect_failure"](error, [
            (machine, "login", "journalctl -b -u display-manager -n 60 --no-pager"),
        ], [machine])
    finally:
        try:
            machine.resume_idle()
        except Exception as error:
            failures.append((machine.name, "idle control", str(error)))
        try:
            machine.copy_from_machine("/home/desktop/application-workspace/artifacts", "applications-" + machine.name)
        except Exception as error:
            failures.append((machine.name, "evidence", str(error)))
        finally:
            try:
                machine.shutdown()
            except Exception as error:
                failures.append((machine.name, "shutdown", str(error)))
    (Path(machine.out_dir) / "application-results.json").write_text(json.dumps(outcomes, ensure_ascii=False, indent=2))
    print(json.dumps(outcomes, ensure_ascii=False), flush=True)
    assert not failures, failures
  '';
}
