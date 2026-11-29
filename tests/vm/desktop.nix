{ inputs, session }:
assert session == "sway" || session == "plasma";
{ pkgs, lib, ... }:
let
  isSway = session == "sway";
  locker = import ../../nix/desktop-lock.nix { inherit pkgs; };
  qtInput =
    pkgs.runCommandCC "qt-input-fixture"
      {
        nativeBuildInputs = [
          pkgs.pkg-config
          pkgs.qt6.wrapQtAppsHook
        ];
        buildInputs = [
          pkgs.qt6.qtbase
          pkgs.qt6.qtwayland
        ];
      }
      ''
        mkdir -p "$out/bin"
        $CXX ${../fixtures/qt_input.cpp} $(pkg-config --cflags --libs Qt6Widgets) -o "$out/bin/qt-input-fixture"
        wrapQtApp "$out/bin/qt-input-fixture"
      '';
  identityDirectory = "/home/desktop/.local/state/identity-fixture";
  identitySource = "/persist/home/desktop/.local/state/identity-fixture/identity.yaml";
  identityFixture =
    if isSway then
      "false"
    else
      "${pkgs.python3.withPackages (ps: [ ps.pyyaml ])}/bin/python3 ${../fixtures/gpg_identity.py}";
  swayKernelPackages = pkgs.linuxPackages_6_18;
  swayKernelPrefix = lib.escapeRegex (lib.versions.majorMinor swayKernelPackages.kernel.version);
  bingCert = pkgs.runCommand "bing-wallpaper-cert" { nativeBuildInputs = [ pkgs.openssl ]; } ''
    mkdir -p "$out"
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
      -subj "/CN=Synthetic Wallpaper CA" \
      -addext "basicConstraints=critical,CA:TRUE" \
      -addext "keyUsage=critical,keyCertSign,cRLSign" \
      -keyout "$out/ca.key" -out "$out/ca.pem"
    openssl req -newkey rsa:2048 -nodes \
      -subj "/CN=www.bing.com" \
      -addext "subjectAltName=DNS:www.bing.com" \
      -keyout "$out/key.pem" -out "$out/server.csr"
    openssl x509 -req -in "$out/server.csr" \
      -CA "$out/ca.pem" -CAkey "$out/ca.key" -CAcreateserial \
      -days 3650 -copy_extensions copyall -out "$out/cert.pem"
    rm -f "$out/ca.key" "$out/server.csr" "$out/ca.srl"
  '';
  wallpaperImages =
    pkgs.runCommand "wallpaper-fixture"
      {
        nativeBuildInputs = [ (pkgs.python3.withPackages (p: [ p.pillow ])) ];
      }
      ''
        mkdir -p "$out"
        python3 - "$out" <<'PY'
        import json, sys
        from pathlib import Path
        from PIL import Image
        root = Path(sys.argv[1])
        images = []
        for date, color in (("202601010000", (180, 40, 70)), ("202601020000", (40, 70, 180))):
            Image.new("RGB", (64, 64), color).save(root / (date + ".jpg"))
            images.append({"fullstartdate": date, "url": "/" + date + ".jpg"})
        Image.new("RGB", (64, 64), (40, 160, 70)).save(root / "personal.png")
        (root / "feed.json").write_text(json.dumps({"images": images}))
        PY
      '';
  wallpaperImagesPath = if isSway then "${wallpaperImages}" else "";
in
{
  name = "native-desktop-${session}";
  enableOCR = true;
  globalTimeout = 1800;
  qemu.forceAccel = true;
  node.pkgsReadOnly = false;
  node.specialArgs = { inherit inputs; };
  defaults = {
    imports = [
      (import ./background.nix { scenario = "desktop"; })
      ../fixtures/vm-sops.nix
      ../../profiles/laptop/persistence.nix
      ../../modules/core/home.nix
      ../../modules/core/cli.nix
      ../../modules/network/connections.nix
      ../../modules/desktop/workstation.nix
      ../../modules/desktop/apps.nix
      ../../modules/desktop/fonts.nix
      ../../modules/services/android.nix
      ../../modules/desktop/productivity.nix
    ];
    _module.args = {
      userName = "desktop";
    };
    time.timeZone = "America/New_York";
    virtualisation = {
      memorySize = 2048;
      cores = 2;
      qemu.options = [ "-vga none -device virtio-gpu-pci" ];
      # A real mount lets the status bar report persistence usage and gives the
      # persistence checks a separate disk that survives guest reboots.
      emptyDiskImages = [ 512 ];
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
    site.desktop.enable = true;
    site.connections.enable = true;
    networking.extraHosts = lib.mkIf isSway "127.0.0.1 www.bing.com";
    security.pki.certificateFiles = lib.optionals isSway [ "${bingCert}/ca.pem" ];
    services.nginx = lib.mkIf isSway {
      enable = true;
      virtualHosts."www.bing.com" = {
        onlySSL = true;
        listen = [
          {
            addr = "127.0.0.1";
            port = 443;
            ssl = true;
          }
        ];
        sslCertificate = "${bingCert}/cert.pem";
        sslCertificateKey = "${bingCert}/key.pem";
        root = wallpaperImages;
        locations."= /HPImageArchive.aspx".proxyPass = "http://127.0.0.1:8450";
      };
    };
    systemd.services.wallpaper-feed = lib.mkIf isSway {
      wantedBy = [ "multi-user.target" ];
      serviceConfig.ExecStart = "${pkgs.python3}/bin/python3 ${pkgs.writeText "wallpaper-feed.py" ''
        import time
        import select
        import socket
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from pathlib import Path

        class Feed(BaseHTTPRequestHandler):
            def do_GET(self):
                hold = Path('/run/wallpaper-hold')

                def holding():
                    try:
                        return hold.read_text().strip()
                    except FileNotFoundError:
                        return None

                operation = holding()
                with Path('/run/wallpaper-requests').open('a') as requests:
                    requests.write('feed ' + (operation or 'scheduled') + '\n')
                if operation is not None:
                    Path('/run/wallpaper-held').write_text(operation)
                deadline = time.monotonic() + 120
                while operation is not None and holding() == operation:
                    if time.monotonic() >= deadline:
                        self.send_error(504, 'wallpaper response was not released')
                        return
                    if select.select([self.connection], [], [], 0)[0] and not self.connection.recv(1, socket.MSG_PEEK):
                        return
                    time.sleep(0.05)
                body = Path('${wallpaperImagesPath}/feed.json').read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        ThreadingHTTPServer(('127.0.0.1', 8450), Feed).serve_forever()
      ''}";
    };
    systemd.user.services.desktop-health.serviceConfig.ExecStartPre =
      pkgs.writeShellScript "health-start-gate" ''
        if [ -p "$XDG_RUNTIME_DIR/vm-health-gate" ]; then
          touch "$XDG_RUNTIME_DIR/vm-health-started"
          read -r release < "$XDG_RUNTIME_DIR/vm-health-gate"
        fi
      '';
    services.safeeyes.enable = true;
    hardware.graphics.enable = true;
    services.displayManager.sddm.settings.Users.MaximumUid = 1000;
    environment.variables = {
      WLR_RENDERER = "pixman";
      LIBGL_ALWAYS_SOFTWARE = "1";
    };
    environment.systemPackages = [
      pkgs.jq
      pkgs.libsecret
      pkgs.glib
      pkgs.xdg-utils
      pkgs.procps
      pkgs.pipewire
      pkgs.kdePackages.kconfig
      pkgs.kdePackages.kdialog
    ]
    ++ lib.optional (!isSway) qtInput;
  };
  nodes =
    if isSway then
      {
        sway = {
          imports = [
            ../../profiles/laptop/boot.nix
            ../../modules/services/virtualbox.nix
          ];
          boot.kernelPackages = swayKernelPackages;
          site.virtualbox.enable = true;
          virtualisation = {
            diskSize = 2048;
            emptyDiskImages = lib.mkForce [
              512
              1024
            ];
            useBootLoader = true;
            mountHostNixStore = true;
            useEFIBoot = true;
          };
          boot.loader.systemd-boot.enable = true;
          # Keep the test driver's serial logs while displaying the graphical
          # passphrase prompt on the VM's framebuffer.
          boot.kernelParams = [ "plymouth.ignore-serial-consoles" ];
          boot.initrd.kernelModules = [ "virtio_gpu" ];
          environment.systemPackages = [
            pkgs.cryptsetup
            pkgs.sbctl
          ];
          specialisation.boot-luks.configuration = {
            imports = [ ../../hosts/laptop2/secureboot.nix ];
            boot.initrd.luks.devices = lib.mkVMOverride {
              cryptroot.device = "/dev/vdc";
            };
            virtualisation.rootDevice = "/dev/mapper/cryptroot";
          };
          systemd.user.services.swayidle.serviceConfig.ExecStart =
            lib.mkForce "${pkgs.swayidle}/bin/swayidle -w timeout 10 '${locker}/bin/desktop-lock' lock '${locker}/bin/desktop-lock' before-sleep '${locker}/bin/desktop-lock'";
          services.displayManager.defaultSession = lib.mkForce "sway";
          environment.variables = {
            WLR_BACKENDS = "drm,libinput,headless";
            WLR_HEADLESS_OUTPUTS = "0";
          };
        };
      }
    else
      {
        plasma = {
          services.displayManager.defaultSession = lib.mkForce "plasma";
          boot.kernelModules = [ "mac80211_hwsim" ];
          # qemu-vm disables wireless with mkVMOverride. NetworkManager uses the
          # real supplicant D-Bus backend against the simulated radio driver.
          networking.wireless.enable = lib.mkOverride 0 true;
          site.cli = {
            enable = true;
            identityFile = identitySource;
          };
          systemd.services.site-identity.unitConfig.ConditionPathExists = identitySource;
          environment.persistence."/persist".users.desktop.directories = [
            ".local/state/identity-fixture"
          ];
          services.openssh = {
            enable = true;
            settings.PasswordAuthentication = false;
          };
          site.connections.enable = true;
          networking.networkmanager = {
            unmanaged = [ "interface-name:eth*" ];
            ensureProfiles = {
              environmentFiles = [ "/etc/fixture-wifi-env" ];
              profiles.baseline = {
                connection = {
                  id = "synthetic-baseline";
                  uuid = "cb4a1532-b748-46ad-8844-26c2fac8cb08";
                  type = "wifi";
                };
                wifi.ssid = "$WIFI_SSID";
                wifi-security = {
                  key-mgmt = "wpa-psk";
                  psk = "$WIFI_PASSWORD";
                };
                ipv4.method = "auto";
                ipv6.method = "auto";
              };
            };
          };
          environment.etc = {
            fixture-wifi-env.text = ''
              WIFI_SSID=synthetic-baseline
              WIFI_PASSWORD=synthetic-passphrase
            '';
          };
        };
      };
  testScript = ''
    import re
    import json
    import shlex
    import runpy
    import tempfile
    import subprocess
    import time
    from datetime import datetime, timedelta, timezone
    import traceback
    from pathlib import Path


    def user(machine, command, fail=False):
        return (machine.fail if fail else machine.succeed)(machine.session_query(command))

    def identity_fixture(machine, operation):
        return user(machine, "${identityFixture} " + operation + " --directory ${identityDirectory}")

    def identity_ready(machine, retained=()):
        options = "".join(" --retained " + purpose for purpose in retained)
        machine.wait_until_succeeds(machine.session_query("${identityFixture} verify --directory ${identityDirectory}" + options), timeout=30)
        for purpose in ("github", "local"):
            assert user(machine, "ssh -n fixture-" + purpose + " whoami").strip() == "desktop"

    def process(name):
        # Match argv[0], including Nix wrappers. Idle managers also contain
        # their lock command in later arguments while the screen is unlocked.
        return "pgrep -u 1000 -f " + shlex.quote(r"^([^ ]*/)?\.?" + re.escape(name) + r"(-wrapped)?( |$)")

    gui = runpy.run_path("${inputs.infra.lib.testing.guiPy}")
    runtime = runpy.run_path("${inputs.infra.lib.testing.runtimePy}")
    visible, login = gui["visible"], gui["login"]
    power_menu = runpy.run_path("${./power_menu.py}")

    def unlock(machine, session, screenshot=None):
        with machine.input_lock:
            locker = {"sway": "swaylock", "KDE": "kscreenlocker_greet"}[session]
            if machine.execute(process(locker))[0] == 0:
                if session == "KDE":
                    # The locker process starts before its surface can receive
                    # input. Wait for the clock, then reveal the password form.
                    visible(machine, r"\d{1,2}:\d{2}", timeout=30, region=(0.2, 0.02, 0.6, 0.36))
                    machine.send_key("ctrl")
                    visible(machine, "Switch User", timeout=30, region=(0.2, 0.25, 0.6, 0.7), consecutive=2)
                    machine.send_key("ctrl", delay=timedelta(milliseconds=150))
                    pid = machine.succeed(process(locker)).strip().splitlines()[-1]
                    gui["qt_password_focus"](machine, pid, time.monotonic() + 30)
                else:
                    machine.wait_until_succeeds(
                        "pid=$(" + process(locker) + " | tail -n 1) && test -n \"$pid\" && grep -qE '/dev/shm/|memfd:' \"/proc/$pid/maps\" && "
                        + machine.session_query("swaymsg -t get_tree | jq -e '[.. | objects | select(.focused? == true and .type? != \"workspace\")] | length == 0'"),
                        timeout=30,
                    )
                    time.sleep(0.25)
                # Capture after the native lock surface has had time to paint,
                # immediately before entering the password, not on process spawn.
                if screenshot:
                    machine.screenshot(screenshot)
                # QEMU holds each key for 100 ms. Let the clear chord release
                # before entering the password through the greeter's keyboard.
                machine.send_key("ctrl-u", delay=timedelta(milliseconds=150))
                machine.send_chars("synthetic-fixture-only", delay=timedelta(milliseconds=150))
                machine.send_key("ret")
                machine.wait_until_fails(process(locker), timeout=30)

    def stop_session(machine, compositor, menu=False, health_busy=False):
        # Finish the synthetic terminal workload before asking the desktop to
        # log out, so Kitty's running-command confirmation needs no response.
        machine.execute(machine.session_query("systemctl --user stop desktop-fixture.service"), timeout=30)
        if compositor == "plasmashell":
            # The session activates Akonadi after the workspace target. Wait
            # for that startup before testing logout from a settled session.
            machine.wait_until_succeeds(machine.session_query(
                "systemctl --user is-active akonadi_control.service"
            ), timeout=90)
        if health_busy:
            user(machine, "mkfifo /run/user/1000/vm-health-gate; "
                 "systemctl --user --no-block restart desktop-health.service")
            machine.wait_until_succeeds(machine.session_query(
                "test -f /run/user/1000/vm-health-started && "
                "test \"$(systemctl --user show desktop-health.service -p SubState --value)\" = start-pre"
            ), timeout=30)
        command = {"sway": "swaymsg exit",
                   "plasmashell": "busctl --user call org.kde.Shutdown /Shutdown org.kde.Shutdown logout"}[compositor]
        # Return to the greeter through the session's own logout entrypoint.
        # Its transient command can be terminated with the graphical session.
        if menu:
            power_menu["confirm"](machine, user, visible, "Log out", shortcut=compositor != "plasmashell")
        else:
            machine.resume_idle()
            status, output = machine.execute(machine.session_query(command), timeout=30)
            machine.invalidate_session_env()
            if status:
                print("Session logout command:", status, output)
        failure = None
        try:
            for unit in ("graphical-session.target", "desktop-health.timer", "site-sway.target", "site-wallpaper.timer", "site-wallpaper-fetch@*.timer"):
                machine.wait_until_fails(machine.session_query("systemctl --user is-active " + shlex.quote(unit)), timeout=60)
            # A late notification must not restart a notifier after logout.
            user(machine, "notify-send 'Session has ended'", True)
            for name in (compositor, "waybar", "mako", "fcitx5"):
                machine.wait_until_fails(process(name), timeout=60)
            machine.wait_for_unit("display-manager.service")
            visible(machine, r"(?i)\bdesktop\b", timeout=60)
            # Cover the logout interval even when the next login creates a
            # new user manager and resets its service restart counters.
            crashes = machine.succeed("journalctl -b COREDUMP_COMM=pipewire --no-pager -q -o cat")
            assert not crashes.strip(), crashes
        except Exception as error:
            failure = error
            runtime["collect_failure"](error, [
                (machine, "logout-processes", "loginctl list-sessions; ps -u 1000 -o pid,ppid,comm"),
                (machine, "logout-units", machine.session_query("systemctl --user status 'site-session-watch@*.service' graphical-session.target")),
                (machine, "logout-schedule", machine.session_query("systemctl --user list-jobs --no-pager; "
                     "systemctl --user list-timers --all 'desktop-health*' 'site-wallpaper*' --no-pager; "
                     "systemctl --user show desktop-health.service site-wallpaper-fetch.service "
                     "-p Id -p ActiveState -p SubState -p Result -p Job")),
                (machine, "logout-journal", "journalctl _UID=1000 -n 120 --no-pager -o short-precise"),
            ])
            raise
        finally:
            try:
                machine.execute("rm -f /run/user/1000/vm-health-gate /run/user/1000/vm-health-started", timeout=10)
            except Exception as error:
                if failure is None:
                    raise
                failure.add_note("Releasing session health gate: " + str(error))

    def power_workloads(machine):
        # A real paused VM process belongs to another user. System power actions
        # must protect it as well as the current user's GUI applications.
        machine.succeed("systemd-run --unit=vm-workload --property=User=nobody ${pkgs.qemu}/bin/qemu-system-x86_64 -machine none -display none -nodefaults -S")
        machine.wait_for_unit("vm-workload.service")
        power_menu["blocked"](machine, user, visible, "Reboot", "QEMU", shortcut=True)
        machine.succeed("systemctl stop vm-workload.service")
        # Queue a backup behind an activating prerequisite; no real data or
        # repository credentials are involved in this systemd workload.
        machine.succeed("systemd-run --unit=backup-prerequisite --no-block --property=Type=oneshot sleep 600")
        machine.succeed("systemd-run --unit=site-backup-fixture-backup --no-block --property=After=backup-prerequisite.service --property=Type=oneshot sleep 600")
        power_menu["blocked"](machine, user, visible, "Power off", "site-backup-fixture-backup", shortcut=True)
        machine.succeed("systemctl stop backup-prerequisite.service")
        machine.wait_until_succeeds("systemctl show site-backup-fixture-backup.service -p MainPID --value | grep -v '^0$'", timeout=30)
        power_menu["blocked"](machine, user, visible, "Reboot", "site-backup-fixture-backup", shortcut=True)
        machine.succeed("systemctl stop site-backup-fixture-backup.service")

    def encrypted_boot(machine):
        # This disk is created by the VM test and contains only synthetic state.
        sbctl_conf = "/run/current-system/specialisation/boot-luks/etc/sbctl/sbctl.conf"
        machine.succeed(f"install -d -m 0700 /persist/etc/secureboot && ln -sfn /persist/etc/secureboot /etc/secureboot && sbctl --config {sbctl_conf} create-keys")
        machine.succeed("printf synthetic-disk-passphrase | cryptsetup luksFormat -q --iter-time=1 /dev/vdc -")
        machine.succeed("printf synthetic-disk-passphrase | cryptsetup luksOpen --key-file - /dev/vdc cryptroot")
        machine.succeed("mkfs.ext4 /dev/mapper/cryptroot")
        machine.succeed("nix-env -p /nix/var/nix/profiles/system --set \"$(readlink -f /run/current-system/specialisation/boot-luks)\"")
        # A bootloader VM seeds its Nix database in the original root image;
        # unlike direct boot, its command line has no regInfo to recreate it.
        # Migrate the initialized synthetic root with its database and profile
        # state, keeping separate mounts (persist/store/boot) in place.
        machine.succeed("mkdir -p /mnt/encrypted-root && mount /dev/mapper/cryptroot /mnt/encrypted-root")
        machine.succeed("systemctl stop nix-daemon.socket nix-daemon.service")
        machine.succeed("${pkgs.rsync}/bin/rsync -aHAXx --exclude=/mnt --exclude=/tmp / /mnt/encrypted-root/")
        machine.succeed("umount /mnt/encrypted-root")
        machine.succeed("rm -rf /boot/EFI/nixos && /nix/var/nix/profiles/system/bin/switch-to-configuration boot")
        machine.succeed(f"compgen -G '/boot/EFI/Linux/*.efi' >/dev/null && sbctl --config {sbctl_conf} verify | grep -F '✓'")
        machine.succeed("sync")
        machine.crash()
        machine.start()
        # Enter the passphrase through the graphical console's keyboard.
        visible(machine, r"(?i)passphrase|password|unlock", timeout=180)
        machine.screenshot("boot-plymouth-breeze-unlock")
        machine.send_chars("synthetic-disk-passphrase", delay=timedelta(milliseconds=150))
        machine.send_key("ret")
        machine.wait_for_unit("display-manager.service", timeout=180)
        machine.succeed("findmnt -n -o SOURCE / | grep -Fx /dev/mapper/cryptroot")
        machine.succeed("sbctl verify | grep -F '✓'")
        login_session(machine, "sway", "sway")
        machine.screenshot("boot-unlocked-sway")
        power_menu["confirm"](machine, user, visible, "Power off", shortcut=True)
        machine.wait_for_shutdown(timeout=timedelta(seconds=120))

    def login_session(machine, session, compositor, *, screenshot=None):
        login(machine, screenshot=screenshot)
        machine.wait_until_succeeds(process(compositor), timeout=180)
        gui["wait_for_session"](machine, session, machine.session_command)
        machine.wait_until_succeeds(machine.session_query("systemctl --user is-active graphical-session.target desktop-health.timer"), timeout=60)
        if session == "KDE":
            machine.wait_until_succeeds(machine.session_query("systemctl --user is-active plasma-plasmashell.service"), timeout=60)
            machine.wait_until_fails(process("ksplashqml"), timeout=90)
        machine.inhibit_idle()
    layout_query = '[.[] | select(.active) | {key: .name, value: {active, scale, rect, current_mode, transform}}] | from_entries'

    def display_layout(machine):
        return json.loads(user(machine, "swaymsg -t get_outputs | jq " + shlex.quote(layout_query)))

    def assert_display_layout(machine, expected):
        query = '(' + layout_query + ') == ' + json.dumps(expected)
        machine.wait_until_succeeds(machine.session_query("swaymsg -t get_outputs | jq -e " + shlex.quote(query)), timeout=30)

    def bar_pixels(machine, raw):
        machine.capture_ppm(raw)
        width, height = gui["ppm_dimensions"](raw)
        pixels = subprocess.check_output(["magick", str(raw), "-crop", f"{width}x1+0+3", "-depth", "8", "RGB:-"], timeout=10)
        return width, height, pixels

    def wallpaper_visible(machine):
        selected = Path(user(machine, "cat ~/.local/state/site-wallpaper/current").strip()).name
        expected = {"202601010000.jpg": (180, 40, 70), "202601020000.jpg": (40, 70, 180),
                    "personal.png": (40, 160, 70)}[selected]
        user(machine, "swaymsg workspace 9")
        with tempfile.TemporaryDirectory() as temporary:
            raw = Path(temporary) / "background.ppm"
            deadline = time.monotonic() + 20
            while True:
                machine.capture_ppm(raw, timeout=gui["remaining"](deadline))
                width, height = gui["ppm_dimensions"](raw)
                pixel = subprocess.check_output(["magick", str(raw), "-crop", f"1x1+{width//3}+{height//2}", "-depth", "8", "RGB:-"], timeout=gui["remaining"](deadline))
                if len(pixel) == 3 and all(abs(a-b) < 5 for a, b in zip(pixel, expected)):
                    break
                assert time.monotonic() < deadline, (selected, list(pixel))
                time.sleep(0.2)
        user(machine, "swaymsg workspace 1")
        return selected

    def wallpaper_fetch_state(machine):
        return json.loads(user(machine, "cat ~/.local/state/site-wallpaper/fetch.json"))

    def wallpaper_due(machine):
        # Move only the synthetic persisted deadline; the production timer,
        # service, HTTPS collection and display path execute unchanged.
        state = wallpaper_fetch_state(machine)
        now = int(machine.succeed("date +%s"))
        state["lastAttempt"] = datetime.fromtimestamp(now - 3601, timezone.utc).isoformat()
        user(machine, "printf '%s' " + shlex.quote(json.dumps(state)) + " > ~/.local/state/site-wallpaper/fetch.json")
        user(machine, "systemctl --user start site-wallpaper-schedule.service")
        return state["lastAttempt"]

    def wallpaper_attempt_finished(machine, previous, result):
        condition = 'select(.lastAttempt != $previous and .result == $result)'
        machine.wait_until_succeeds(machine.session_query(
            "jq -e --arg previous " + shlex.quote(previous) + " --arg result " + shlex.quote(result)
            + " " + shlex.quote(condition) + " ~/.local/state/site-wallpaper/fetch.json"
        ), timeout=45)
        machine.wait_until_succeeds(machine.session_query(
            "systemctl --user list-units --all --output=json 'site-wallpaper-fetch@*.timer'"
            " | jq -e '[.[] | select(.sub == \"waiting\")] | length == 1'"
        ), timeout=30)

    def click_eye(machine, color, expected):
        # Locate the visible button's background and click through the VM tablet.
        with tempfile.TemporaryDirectory() as temporary:
            raw = Path(temporary) / "eye.ppm"
            width, height, pixels = bar_pixels(machine, raw)
            positions = [x for x in range(width) if pixels[3*x:3*x+3] == bytes.fromhex(color)]
            assert positions, "Idle inhibitor button is not visible"
            x = positions[len(positions)//2]
            machine.click(x, 12, width, height)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                machine.capture_ppm(raw, timeout=gui["remaining"](deadline))
                pixel = subprocess.check_output(["magick", str(raw), "-crop", f"1x1+{x}+3", "-depth", "8", "RGB:-"], timeout=gui["remaining"](deadline))
                if pixel == bytes.fromhex(expected):
                    return
                time.sleep(0.1)
            raise AssertionError("Idle inhibitor button did not change state")

    def hover_status(machine):
        output = json.loads(user(machine, "swaymsg -t get_outputs"))[0]
        original = output["current_mode"]
        user(machine, "swaymsg output " + output["name"] + " mode 1920x1080")
        machine.wait_until_succeeds(machine.session_query("swaymsg -t get_outputs | jq -e 'any(.[]; .current_mode.width == 1920 and .current_mode.height == 1080)'"), timeout=30)
        with tempfile.TemporaryDirectory() as temporary:
            raw = Path(temporary) / "bar.ppm"
            width, height, pixels = bar_pixels(machine, raw)
            assert (width, height) == (1920, 1080), (width, height)
            networks = [x for x in range(width) if pixels[3*x:3*x+3] == bytes.fromhex("21618c")]
            clocks = [x for x in range(width) if pixels[3*x:3*x+3] == bytes.fromhex("45525e")]
            assert networks and clocks, "Network and clock modules must be visible"
            for name, x, text in (("network", networks[0] + 10, r"(?i)Interface.*eth"),
                                  ("calendar", clocks[0] + 20, r"(?i)Mo.*Tu.*We"),
                                  ("shanghai", clocks[-1] - 20, r"Asia/Shanghai")):
                machine.move_pointer(x, 12, width, height)
                visible(machine, text, timeout=20, region=(0, 0, 1, 0.4))
                machine.screenshot("desktop-tooltip-" + name)
            machine.move_pointer(width // 2, height // 2, width, height)
        user(machine, "swaymsg output " + output["name"] + " mode " + str(original["width"]) + "x" + str(original["height"]))

    def exercise_session(machine, session, compositor):
        machine.wait_for_unit("persist.mount")
        machine.wait_for_unit("home-manager-desktop.service")
        machine.succeed(
            "test \"$(cat /proc/sys/kernel/io_uring_disabled)\" = 1 && "
            "test \"$(cat /run/secrets/vm-smoke)\" = synthetic-sops-ready && "
            "/run/wrappers/bin/sudo --version | grep -qi sudo-rs"
        )
        if session == "sway":
            machine.succeed(r"uname -r | grep -E '^${swayKernelPrefix}\.' && modprobe vboxdrv && test -c /dev/vboxdrv")
            now = int(machine.succeed("date +%s"))
            saved_fetch = {"lastAttempt": datetime.fromtimestamp(now, timezone.utc).isoformat(), "result": "unchanged"}
            machine.succeed("install -d -o desktop -g users /home/desktop/Pictures/wallpaper /home/desktop/.local/state/site-wallpaper")
            machine.succeed("install -o desktop -g users ${wallpaperImagesPath}/personal.png /home/desktop/Pictures/wallpaper/personal.png")
            machine.succeed("runuser -u desktop -- sh -c " + shlex.quote(
                "printf '%s' /home/desktop/Pictures/wallpaper/personal.png > ~/.local/state/site-wallpaper/current; "
                "printf '%s' " + shlex.quote(json.dumps(saved_fetch)) + " > ~/.local/state/site-wallpaper/fetch.json"
            ))
        login_session(machine, session, compositor, screenshot="sddm-" + machine.name)
        unlock(machine, session)
        if session == "sway":
            machine.wait_for_unit("nginx.service")
            assert wallpaper_visible(machine) == "personal.png"
            assert wallpaper_fetch_state(machine) == saved_fetch
            machine.succeed("test ! -e /run/wallpaper-requests")
            # Hold the HTTPS response while observing the restored local background.
            machine.succeed("printf restore-background > /run/wallpaper-hold")
            previous_attempt = wallpaper_due(machine)
            machine.wait_until_succeeds("grep -Fx restore-background /run/wallpaper-held", timeout=60)
            assert wallpaper_visible(machine) == "personal.png"
            machine.succeed("rm /run/wallpaper-hold")
            wallpaper_attempt_finished(machine, previous_attempt, "new")
            machine.wait_until_succeeds(machine.session_query("grep -F 202601020000.jpg ~/.local/state/site-wallpaper/current"), timeout=30)
            assert wallpaper_visible(machine) == "202601020000.jpg"
            initial_files = user(machine, "stat -c '%n %i %Y' ~/Pictures/wallpaper/*")
            assert len(initial_files.splitlines()) == 3, initial_files
            previous_attempt = wallpaper_due(machine)
            wallpaper_attempt_finished(machine, previous_attempt, "unchanged")
            assert user(machine, "stat -c '%n %i %Y' ~/Pictures/wallpaper/*") == initial_files
            previous = wallpaper_visible(machine)
            machine.succeed("systemctl stop nginx")
            previous_attempt = wallpaper_due(machine)
            wallpaper_attempt_finished(machine, previous_attempt, "failed")
            assert wallpaper_visible(machine) == previous
            user(machine, "systemctl --user start site-wallpaper.service")
            assert wallpaper_visible(machine) != previous
            user(machine, "swaymsg reload")
            wallpaper_visible(machine)
            machine.succeed("systemctl start nginx")
        else:
            user(machine, "systemctl --user is-active site-wallpaper.timer", True)
        machine.wait_until_succeeds(machine.session_query("printf 'wallet-fixture' | timeout 20 secret-tool store --label=Desktop-test purpose desktop-test"), timeout=60)
        assert user(machine, "timeout 15 secret-tool lookup purpose desktop-test").strip() == "wallet-fixture"
        user(machine, "gdbus call --session --dest org.freedesktop.portal.Desktop --object-path /org/freedesktop/portal/desktop --method org.freedesktop.DBus.Properties.Get org.freedesktop.portal.Settings version")
        assert user(machine, "xdg-mime query default inode/directory").strip() == "org.kde.dolphin.desktop"
        # PipeWire may be socket activated on a VM with no sound hardware.
        user(machine, "timeout 20 pw-cli info 0")
        machine.wait_until_succeeds(machine.session_query("systemctl --user is-active pipewire.service wireplumber.service"), timeout=60)
        # Launch through the actual imported systemd user environment.
        font_sample = "Native desktop / 原生桌面\nABCD|ABCD|\n中文|中文|\n0O 1lI == === != => <= <=> ->\n☺ ☺️ ❤ ❤️ ✈ ✈️\n😀 🚀 🧪 👩🏽‍💻 🇨🇳 1️⃣\n"
        terminal = "printf '%s' " + shlex.quote(font_sample) + "; sleep 600"
        user(machine, "systemd-run --user --collect --unit=desktop-fixture kitty --debug-font-fallback --title Desktop-fixture sh -c " + shlex.quote(terminal))
        machine.wait_until_succeeds(machine.session_query("systemctl --user is-active desktop-fixture.service"))
        machine.wait_until_succeeds(process("kitty"))
        # Wait for the actual window, including Plasma's software-rendered splash.
        visible(machine, "Native desktop", timeout=180)
        machine.screenshot("kitty-fonts-" + machine.name)
        if session == "sway":
            user(machine, "systemctl --user is-active site-sway.target waybar.service mako.service nm-applet.service")
            machine.wait_until_succeeds(machine.session_query("swaymsg -t get_tree | grep Desktop-fixture"))
        else:
            user(machine, "systemctl --user is-active site-sway.target", True)
            im_pid = user(machine, "busctl --user call org.freedesktop.DBus /org/freedesktop/DBus org.freedesktop.DBus GetConnectionUnixProcessID s org.fcitx.Fcitx5").strip().split()[1]
            im_parent = machine.succeed("ps -o ppid= -p " + im_pid).strip()
            assert im_parent in machine.succeed(process("kwin_wayland")).splitlines(), im_parent
            machine.succeed("tr '\\0' '\\n' < /proc/" + im_pid + "/environ | grep '^WAYLAND_SOCKET='")
            # Exercise the real Qt Wayland text-input path through KWin/Fcitx,
            # not a pre-rendered CJK string or a D-Bus name alone.
            user(machine, "rm -f /run/user/1000/ime-state.json /run/user/1000/ime-result; systemd-run --user --collect --unit=ime-fixture sh -c 'QT_QPA_PLATFORM=wayland qt-input-fixture > /run/user/1000/ime-result'")
            deadline = time.monotonic() + 90
            with machine.input_lock, machine.action(deadline):
                machine.wait_until_succeeds("jq -e .focused /run/user/1000/ime-state.json", timeout=gui["remaining"](deadline))
                machine.screenshot(machine.name + "-input-ready")
                gui["input_method"](machine, machine.session_query, True, deadline)
                machine.send_chars("nihao")
                machine.wait_until_succeeds("jq -e '.preedit | test(\"^ni.?hao$|^你好$\")' /run/user/1000/ime-state.json", timeout=gui["remaining"](deadline))
                machine.send_chars(" ")
                machine.wait_until_succeeds("jq -e '.text == \"你好\" and .preedit == \"\"' /run/user/1000/ime-state.json", timeout=gui["remaining"](deadline))
                machine.send_key("ret")
                machine.wait_until_succeeds(machine.session_query("test -s /run/user/1000/ime-result"), timeout=30)
                entered = user(machine, "cat /run/user/1000/ime-result").strip()
            assert entered == "你好", entered
            controller = "busctl --user call org.fcitx.Fcitx5 /controller org.fcitx.Fcitx.Controller1 "
            user(machine, controller + "SetConfig sv fcitx://config/addon/pinyin 'a{sv}' 1 PageSize s 9")
            user(machine, controller + "Save")
            user(machine, "test ! -L ~/.config/fcitx5/profile; grep -Fx PageSize=9 ~/.config/fcitx5/conf/pinyin.conf; test -s ~/.local/share/fcitx5/pinyin/user.history")
            user(machine, "mkdir -p ~/.ssh/hosts.d; printf 'Host fixture\\n  HostName override.example\\n' > ~/.ssh/hosts.d/local.conf")
            assert "hostname override.example" in user(machine, "ssh -G fixture")
            identity_fixture(machine, "create")
            keys = json.loads(user(machine, "cat ${identityDirectory}/metadata.json"))
            missing_key = "/home/desktop/.gnupg/private-keys-v1.d/" + keys["ios"]["keygrip"] + ".key"
            user(machine, "mv " + missing_key + " ${identityDirectory}/ios.key")
            machine.succeed("systemctl restart site-identity.service")
            user(machine, "gpg --batch --import /run/site-identity/desktop/current/public.asc")
            machine.wait_until_succeeds(machine.session_query("systemctl --user is-failed site-gpg-ssh-identities.service"), timeout=30)
            user(machine, "${identityFixture} verify --directory ${identityDirectory} --missing ios")
            assert user(machine, "ssh -n fixture-github whoami").strip() == "desktop"
            user(machine, "mv ${identityDirectory}/ios.key " + missing_key)
            identity_ready(machine)
            assert user(machine, "ssh -n fixture-gitlab whoami").strip() == "desktop"
            user(machine, "git init ${identityDirectory}/repo && cd ${identityDirectory}/repo && git signing && git commit --allow-empty -m 'Declared GPG identity' && git verify-commit HEAD")
            user(machine, "cp /etc/ssh/gpg.github." + keys["github"]["keyid"] + ".pub ${identityDirectory}/previous.pub")
            identity_fixture(machine, "rotate")
            machine.succeed("systemctl restart site-identity.service")
            identity_ready(machine, retained=("github", "gitlab"))
            assert user(machine, "ssh -n -F /dev/null -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -i ${identityDirectory}/previous.pub desktop@localhost whoami").strip() == "desktop"
            for purpose in ("github", "gitlab"):
                user(machine, "gpg-connect-agent " + shlex.quote("KEYATTR " + keys[purpose]["keygrip"] + " Use-for-ssh: false") + " /bye")
            identity_ready(machine)
            user(machine, "cd ${identityDirectory}/repo && git commit --allow-empty -m 'Updated SSH identity' && git verify-commit HEAD")
            machine.wait_until_succeeds(machine.session_query("nmcli -g 802-11-wireless.ssid connection show synthetic-baseline | grep -Fx synthetic-baseline"), timeout=60)
            machine.wait_until_succeeds("nmcli -t -f DEVICE,TYPE device | grep '^wlan0:wifi$'", timeout=60)
            user(machine, "nmcli connection add type wifi con-name synthetic-saved ifname wlan0 ssid synthetic-saved wifi-sec.key-mgmt wpa-psk wifi-sec.psk synthetic-passphrase-2")
            machine.succeed("test $(stat -c %a /persist/etc/NetworkManager/system-connections/synthetic-saved.nmconnection) = 600")
            assert user(machine, "kreadconfig6 --file kdeglobals --group General --key font").startswith("Noto Sans,10,")
            assert user(machine, "kreadconfig6 --file kdeglobals --group General --key fixed").startswith("Sarasa Term SC,11,")
            user(machine, "kwriteconfig6 --file ~/.config/kdeglobals --group General --key font 'Noto Sans,12,-1,5,50,0,0,0,0,0'")
            for name in ("kdeglobals", "kwinrc", "plasmashellrc", "plasma-org.kde.plasma.desktop-appletsrc"):
                user(machine, f"test -w /persist/home/desktop/.config/{name} && test -L /home/desktop/.config/{name}")
            user(machine, "kwriteconfig6 --file /home/desktop/.config/kdeglobals --group VMTest --key State first-login; grep -Fx State=first-login /persist/home/desktop/.config/kdeglobals")
        # A process/window can exist before its first frame, and Plasma's
        # splash can still cover it. Capture the usable desktop, not startup.
        unlock(machine, session)
        visible(machine, "Native desktop", timeout=90)
        if session == "sway":
            user(machine, "systemd-run --user --collect --unit=tabbed-fixture kitty --title Tabbed-fixture sleep 120")
            query = '[.. | objects | select(.layout? == "tabbed") | [.. | objects | select(.name? == "Desktop-fixture" or .name? == "Tabbed-fixture")] | length] | any(. >= 2)'
            machine.wait_until_succeeds(machine.session_query("swaymsg -t get_tree | jq -e " + shlex.quote(query)), timeout=30)
            user(machine, "systemctl --user stop tabbed-fixture.service")
            visible(machine, "Native desktop", timeout=30)
        # Exercise the reminder's real GTK window and command interface in
        # the production service sandbox, then return to the active desktop.
        machine.wait_until_succeeds(machine.session_query("systemctl --user is-active safeeyes.service"), timeout=60)
        machine.wait_until_succeeds(machine.session_query("busctl --user status io.github.slgobinath.SafeEyes"), timeout=60)
        # Smart Pause resumes on user activity, independently of screen locking.
        machine.move_pointer(80, 80, 100, 100)
        machine.wait_until_succeeds(machine.session_query("timeout 10 safeeyes --status | tee /run/user/1000/safeeyes-status | grep 'Next break at'"), timeout=60)
        user(machine, "safeeyes --take-break")
        visible(machine, "Skip", timeout=30)
        user(machine, "safeeyes --disable")
        visible(machine, "Native desktop", timeout=30)
        if session == "sway":
            # The compositor owns clipboard helpers for the session. A short
            # transient service would terminate them when its main process exits.
            user(machine, "swaymsg exec 'desktop-shot screen copy'")
            machine.wait_until_succeeds(machine.session_query("wl-paste --type image/png > /run/user/1000/screenshot.png"), timeout=30)
            machine.succeed("test $(od -An -tx1 -N8 /run/user/1000/screenshot.png | tr -d ' \\n') = 89504e470d0a1a0a")
            user(machine, "desktop-shot screen save; test -s ~/Pictures/$(ls -t ~/Pictures | head -n1)")
            hover_status(machine)
        machine.resume_idle()
        if session == "sway":
            click_eye(machine, "2d3436", "ecf0f1")
            machine.sleep(14)
            machine.fail(process("swaylock"))
            machine.screenshot("desktop-sway-keep-active")
            machine.send_key("meta_l-semicolon", delay=timedelta(milliseconds=150))
            machine.wait_until_succeeds(process("swaylock"), timeout=30)
            unlock(machine, session)
            click_eye(machine, "ecf0f1", "2d3436")
        machine.send_key("ctrl")
        locker = {"sway": "swaylock", "KDE": "kscreenlocker_greet"}[session]
        machine.wait_until_succeeds(process(locker), timeout=25 if session == "sway" else 85)
        unlock(machine, session, screenshot="desktop-" + session.lower() + "-idle-lock")
        visible(machine, "Native desktop", timeout=30)
        if session == "sway":
            machine.send_key("meta_l-semicolon", delay=timedelta(milliseconds=150))
            machine.wait_until_succeeds(process(locker), timeout=30)
            unlock(machine, session, screenshot="desktop-" + session + "-manual-lock")
        machine.inhibit_idle()
        # Exercise D-Bus activation after the WM's notifier has stopped, not
        # merely the explicit startup path. Plasma must own its native name.
        notifier = {"sway": "mako", "KDE": "plasmashell"}[session]
        if session != "KDE":
            user(machine, "systemctl --user stop " + notifier + ".service")
            machine.wait_until_fails(process(notifier), timeout=30)
        # Software rendering and OCR can take longer than the normal 8-second
        # notification timeout. Keep this synthetic notification until teardown.
        user(machine, "notify-send --expire-time=0 --app-name=Desktop-check 'Desktop ready' '中文通知 · Session services ready'")
        owner = user(machine, "busctl --user call org.freedesktop.DBus /org/freedesktop/DBus org.freedesktop.DBus GetConnectionUnixProcessID s org.freedesktop.Notifications").strip().split()[1]
        assert owner in machine.succeed(process(notifier)).splitlines(), (session, owner)
        if session == "KDE":
            machine.fail(process("mako"))
        visible(machine, "Desktop ready", timeout=30)
        machine.screenshot("desktop-" + session.lower())
        if session == "sway":
            user(machine, "systemctl --user is-active kanshi.service")
            primary = json.loads(user(machine, "swaymsg -t get_outputs"))[0]["name"]
            def save_display_combination(expected):
                user(machine, "systemctl --user start wdisplays.service")
                visible(machine, r"(?i)Resolution|Scale", timeout=30)
                display_pid = user(machine, "systemctl --user show wdisplays.service --property=MainPID --value").strip()
                user(machine, "swaymsg '[pid=" + display_pid + "] focus'")
                with machine.input_lock:
                    # Alt+P focuses Position; Page Up moves it ten pixels right.
                    # Ctrl+Enter activates the window's Apply button.
                    for key in ("alt-p", "pgup", "tab"):
                        machine.send_key(key, delay=timedelta(milliseconds=150))
                    visible(machine, r"Apply Changes", timeout=30)
                    machine.send_key("ctrl-ret", delay=timedelta(milliseconds=150))
                machine.wait_until_succeeds(machine.session_query("grep -F -- " + shlex.quote(expected) + " ~/.config/kanshi/config"), timeout=30)
                user(machine, "systemctl --user stop wdisplays.service")
                return display_layout(machine)
            user(machine, "swaymsg output " + primary + " scale 1.25")
            saved_single = save_display_combination("scale 1.25")
            user(machine, "swaymsg create_output")
            machine.wait_until_succeeds(machine.session_query("swaymsg -t get_outputs | jq -e '.[] | select(.name == \"HEADLESS-1\" and .active)'"))
            user(machine, "swaymsg output " + primary + " scale 1")
            width = next(o["rect"]["width"] for o in json.loads(user(machine, "swaymsg -t get_outputs")) if o["name"] == primary)
            # The gap accommodates the position edit in either display's tab.
            user(machine, "swaymsg output HEADLESS-1 scale 1.5 pos " + str(width + 32) + " 0")
            saved_dual = save_display_combination("scale 1.5")
            machine.wait_until_succeeds(machine.session_query("swaymsg -t get_outputs | jq -e '.[] | select(.name == \"HEADLESS-1\" and .scale == 1.5)'"))
            outputs = json.loads(user(machine, "swaymsg -t get_outputs"))
            active = sorted((o for o in outputs if o["active"]), key=lambda o: o["rect"]["x"])
            assert len(active) == 2 and active[1]["rect"]["x"] >= active[0]["rect"]["x"] + active[0]["rect"]["width"]
            user(machine, "swaymsg output HEADLESS-1 unplug")
            assert_display_layout(machine, saved_single)
            wallpaper_visible(machine)
            power_workloads(machine)
            saved_wallpaper = wallpaper_visible(machine)
            saved_fetch = wallpaper_fetch_state(machine)
            requests = machine.succeed("cat /run/wallpaper-requests")
        stop_session(machine, compositor, menu=True, health_busy=True)
        login_session(machine, session, compositor)
        user(machine, "systemctl --user start desktop-health.service")
        if session == "sway":
            assert_display_layout(machine, saved_single)
            assert wallpaper_visible(machine) == saved_wallpaper
            assert wallpaper_fetch_state(machine) == saved_fetch
            assert machine.succeed("cat /run/wallpaper-requests") == requests
            # The server acknowledges the request while the real downloader
            # waits for its response. Log out through Sway during that transfer.
            machine.succeed("printf logout-download > /run/wallpaper-hold")
            try:
                wallpaper_due(machine)
                machine.wait_until_succeeds("grep -Fx logout-download /run/wallpaper-held", timeout=60)
                downloading = wallpaper_fetch_state(machine)
                assert downloading["result"] == "running", downloading
                stop_session(machine, compositor)
                saved_fetch = json.loads(machine.succeed("cat /home/desktop/.local/state/site-wallpaper/fetch.json"))
                assert saved_fetch["result"] == "interrupted", saved_fetch
                assert saved_fetch["lastAttempt"] == downloading["lastAttempt"], saved_fetch
                requests = machine.succeed("cat /run/wallpaper-requests")
            finally:
                machine.execute("rm -f /run/wallpaper-hold")
            login_session(machine, session, compositor)
            assert wallpaper_visible(machine) == saved_wallpaper
            assert wallpaper_fetch_state(machine) == saved_fetch
            assert machine.succeed("cat /run/wallpaper-requests") == requests
            boot_id = machine.succeed("cat /proc/sys/kernel/random/boot_id").strip()
            power_menu["confirm"](machine, user, visible, "Reboot", shortcut=True)
            machine.machine.connected = False
            machine.wait_for_unit("display-manager.service", timeout=180)
            assert machine.succeed("cat /proc/sys/kernel/random/boot_id").strip() != boot_id
            login_session(machine, session, compositor)
            assert user(machine, "timeout 15 secret-tool lookup purpose desktop-test").strip() == "wallet-fixture"
            assert wallpaper_visible(machine) == saved_wallpaper
            assert wallpaper_fetch_state(machine) == saved_fetch
            machine.succeed("test ! -e /run/wallpaper-requests")
            machine.wait_until_succeeds(machine.session_query("systemctl --user is-active kanshi.service"))
            assert_display_layout(machine, saved_single)
            user(machine, "swaymsg create_output")
            assert_display_layout(machine, saved_dual)
            with machine.allow_idle():
                machine.send_key("meta_l-semicolon", delay=timedelta(milliseconds=150))
                machine.wait_until_succeeds(process(locker), timeout=30)
                unlock(machine, session, screenshot="desktop-" + session + "-layout-lock")
            stop_session(machine, compositor)
        if session == "KDE":
            identity_ready(machine)
            stop_session(machine, compositor)
            learned = machine.succeed("sha256sum /persist/home/desktop/.local/share/fcitx5/pinyin/user.dict /persist/home/desktop/.local/share/fcitx5/pinyin/user.history")
            # Recreate the home link as an ephemeral root would, while keeping
            # its existing persistent data. Atomic writes must survive reboot.
            machine.succeed("test -L /home/desktop/.config/kdeglobals && rm /home/desktop/.config/kdeglobals")
            machine.reboot()
            login_session(machine, session, compositor)
            assert user(machine, "timeout 15 secret-tool lookup purpose desktop-test").strip() == "wallet-fixture"
            user(machine, "test -L /home/desktop/.config/kdeglobals && grep -Fx State=first-login /persist/home/desktop/.config/kdeglobals")
            assert user(machine, "kreadconfig6 --file kdeglobals --group General --key font").startswith("Noto Sans,12,")
            machine.wait_until_succeeds(machine.session_query("kreadconfig6 --file gtk-3.0/settings.ini --group Settings --key gtk-font-name | grep -E '^Noto Sans,? +12$'"), timeout=30)
            user(machine, "kwriteconfig6 --file /home/desktop/.config/kdeglobals --group VMTest --key State after-reboot; grep -Fx State=after-reboot /persist/home/desktop/.config/kdeglobals")
            machine.wait_until_succeeds(machine.session_query("busctl --user status org.fcitx.Fcitx5"))
            assert '"PageSize" s "9"' in user(machine, controller + "GetConfig s fcitx://config/addon/pinyin")
            assert learned == machine.succeed("sha256sum /persist/home/desktop/.local/share/fcitx5/pinyin/user.dict /persist/home/desktop/.local/share/fcitx5/pinyin/user.history")
            assert "hostname override.example" in user(machine, "ssh -G fixture")
            identity_ready(machine)
            user(machine, "cd ${identityDirectory}/repo && git verify-commit HEAD && git commit --allow-empty -m 'Identity after reboot' && git verify-commit HEAD")
            machine.wait_until_succeeds(machine.session_query("nmcli -g 802-11-wireless.ssid connection show synthetic-baseline | grep -Fx synthetic-baseline"), timeout=60)
            assert user(machine, "nmcli -g 802-11-wireless.ssid connection show synthetic-saved").strip() == "synthetic-saved"
            machine.wait_until_succeeds("test \"$(nmcli -s -g 802-11-wireless-security.psk connection show synthetic-saved)\" = synthetic-passphrase-2", timeout=30)
            user(machine, "test -s /persist/home/desktop/.config/kwinoutputconfig.json")
            stop_session(machine, compositor)

    failures = []
    raw_machine, session, compositor = (${session}, ${
      builtins.toJSON (if isSway then "sway" else "KDE")
    }, ${builtins.toJSON (if isSway then "sway" else "plasmashell")})
    machine = gui["Desktop"](raw_machine)
    try:
        with subtest(session):
            machine.start(allow_reboot=True)
            exercise_session(machine, session, compositor)
            if session == "sway":
                encrypted_boot(machine)
    except Exception as error:
        traceback.print_exc()
        failures.append((session, str(error)))
        captures = [
            (machine, "home", "journalctl -b -u home-manager-desktop.service -n 80 --no-pager"),
            (machine, "session", "journalctl _UID=1000 -n 100 --no-pager"),
            (machine, "identity", "journalctl -b -u site-identity -u sshd -n 80 --no-pager; " + machine.session_query("systemctl --user status site-gpg-ssh-identities.service site-gpg-ssh-identities.path; journalctl --user -u site-gpg-ssh-identities.service -n 80 --no-pager")),
            (machine, "idle", machine.session_query("systemctl --user status swayidle vm-idle-inhibit")),
            (machine, "environment", machine.session_query("systemctl --user show-environment") + "; cat /run/user/1000/safeeyes-status; journalctl _SYSTEMD_USER_UNIT=safeeyes.service -b -n 80 --no-pager"),
            (machine, "wallpaper", "cat /run/wallpaper-requests /run/wallpaper-held; cat /home/desktop/.local/state/site-wallpaper/fetch.json; journalctl -u wallpaper-feed -n 50 --no-pager"),
        ]
        runtime["collect_failure"](error, captures, [machine])
    finally:
        try:
            machine.resume_idle()
        except Exception as error:
            failures.append((session, "idle control: " + str(error)))
        try:
            machine.shutdown()
        except Exception as error:
            failures.append((session, "shutdown: " + str(error)))
    assert not failures, failures
  '';
}
