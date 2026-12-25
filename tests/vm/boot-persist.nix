{ inputs }:
{ pkgs, lib, ... }:
let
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
  identityFixture = "${
    pkgs.python3.withPackages (ps: [ ps.pyyaml ])
  }/bin/python3 ${../fixtures/gpg_identity.py}";
  swayKernelPackages = pkgs.linuxPackages_6_18;
  swayKernelPrefix = lib.escapeRegex (lib.versions.majorMinor swayKernelPackages.kernel.version);
  encryptedVolume = name: {
    device = "/dev/mapper/cryptroot";
    fsType = "btrfs";
    neededForBoot = true;
    options = [
      "subvol=/${name}"
      "compress=zstd"
      "noatime"
    ];
  };
in
{
  name = "boot-persist";
  enableOCR = true;
  globalTimeout = 1800;
  qemu.forceAccel = true;
  node.pkgsReadOnly = false;
  node.specialArgs = { inherit inputs; };
  nodes.sway = {
    imports = [
      (import ./sway-common.nix { scenario = "boot-persist"; })
      ../../profiles/laptop/boot.nix
      ../../modules/network/connections.nix
      ../../modules/services/virtualbox.nix
    ];
    virtualisation = {
      memorySize = 2048;
      qemu.options = [ "-vga none -device virtio-gpu-pci" ];
      # /dev/vdb stages persistent state for the encrypted volume on /dev/vdc.
      emptyDiskImages = [
        512
        1024
      ];
      useBootLoader = true;
      mountHostNixStore = true;
      useEFIBoot = true;
      efi = {
        OVMF = pkgs.OVMFFull;
        keepVariables = true;
      };
    };
    boot.loader.systemd-boot.enable = true;
    boot.supportedFilesystems = [ "btrfs" ];
    system.activationScripts.vmSopsKey.text = lib.mkMerge [
      (lib.mkBefore "if [ ! -e /persist/var/lib/sops-nix/keys.txt ]; then")
      (lib.mkAfter "fi")
    ];
    # Keep the test driver's serial logs while displaying the graphical
    # passphrase prompt on the VM's framebuffer.
    boot.kernelParams = [ "plymouth.ignore-serial-consoles" ];
    boot.initrd.kernelModules = [ "virtio_gpu" ];
    specialisation.boot-luks.configuration = {
      imports = [ ../../hosts/laptop2/secureboot.nix ];
      boot.initrd.luks.devices = lib.mkVMOverride {
        cryptroot.device = "/dev/vdc";
      };
      boot.initrd.supportedFilesystems = [ "btrfs" ];
      virtualisation.fileSystems = {
        "/" = lib.mkForce {
          device = "none";
          fsType = "tmpfs";
          options = [
            "defaults"
            "size=1G"
            "mode=755"
          ];
        };
        "/boot".neededForBoot = true;
        "/persist" = lib.mkForce (encryptedVolume "persist");
        "/nix" = encryptedVolume "nix";
      };
      system.activationScripts.vmSopsKey.text = lib.mkForce "";
    };
    site.virtualbox.enable = true;
    site.connections.enable = true;
    boot.kernelModules = [ "mac80211_hwsim" ];
    # qemu-vm disables wireless with mkVMOverride. NetworkManager uses the
    # real supplicant D-Bus backend against the simulated radio driver.
    networking.wireless.enable = lib.mkOverride 0 true;
    site.cli.identityFile = identitySource;
    systemd.services.site-identity.unitConfig.ConditionPathExists = identitySource;
    environment.persistence."/persist".users.desktop.directories = [
      ".local/state/identity-fixture"
    ];
    services.openssh = {
      enable = true;
      settings.PasswordAuthentication = false;
    };
    networking.networkmanager.ensureProfiles = {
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
    environment.etc.fixture-wifi-env.text = ''
      WIFI_SSID=synthetic-baseline
      WIFI_PASSWORD=synthetic-passphrase
    '';
    environment.systemPackages = [
      pkgs.libsecret
      pkgs.kdePackages.kconfig
      pkgs.cryptsetup
      pkgs.sbctl
      qtInput
    ];
  };
  testScript = ''
    import json
    import re
    import runpy
    import shlex
    import time
    from datetime import timedelta


    def user(machine, command, fail=False):
        return (machine.fail if fail else machine.succeed)(machine.session_query(command))

    def identity_fixture(machine, operation):
        return user(machine, "${identityFixture} " + operation + " --directory ${identityDirectory}")

    def identity_ready(machine, retained=()):
        options = "".join(" --retained " + purpose for purpose in retained)
        machine.wait_until_succeeds(
            machine.session_query("${identityFixture} verify --directory ${identityDirectory}" + options),
            timeout=30,
        )
        for purpose in ("github", "local"):
            assert user(machine, "ssh -n fixture-" + purpose + " whoami").strip() == "desktop"

    def process(name):
        return "pgrep -u 1000 -f " + shlex.quote(r"^([^ ]*/)?\.?" + re.escape(name) + r"(-wrapped)?( |$)")

    gui = runpy.run_path("${inputs.infra.lib.testing.guiPy}")
    runtime = runpy.run_path("${inputs.infra.lib.testing.runtimePy}")
    visible, login = gui["visible"], gui["login"]
    power_menu = runpy.run_path("${./power_menu.py}")

    def login_session(machine, *, screenshot=None):
        login(machine, screenshot=screenshot)
        machine.wait_until_succeeds(process("sway"), timeout=180)
        gui["wait_for_session"](machine, "sway", machine.session_command)
        machine.wait_until_succeeds(
            machine.session_query("systemctl --user is-active graphical-session.target && systemctl --user is-active site-sway.target"),
            timeout=60,
        )
        machine.inhibit_idle()

    controller = "busctl --user call org.fcitx.Fcitx5 /controller org.fcitx.Fcitx.Controller1 "
    learned_files = "sha256sum /persist/home/desktop/.local/share/fcitx5/pinyin/{user.dict,user.history}"

    def exercise_qt_input(machine):
        def wait_for_input(condition):
            machine.wait_until_succeeds(
                "jq -e " + shlex.quote(condition) + " /run/user/1000/ime-state.json",
                timeout=gui["remaining"](deadline),
            )

        user(
            machine,
            "rm -f /run/user/1000/ime-state.json /run/user/1000/ime-result; "
            "systemd-run --user --collect --unit=ime-fixture sh -c 'QT_QPA_PLATFORM=wayland qt-input-fixture > /run/user/1000/ime-result'",
        )
        deadline = time.monotonic() + 90
        with machine.input_lock, machine.action(deadline):
            machine.wait_until_succeeds(
                machine.session_query("swaymsg '[title=\"^Native-input-check$\"] focus'"),
                timeout=gui["remaining"](deadline),
            )
            wait_for_input(".focused")
            machine.screenshot(machine.name + "-input-ready")
            machine.send_key("a")
            machine.send_key("shift-b")
            machine.send_key("c")
            wait_for_input('.text == "aBc" and .preedit == ""')
            machine.send_key("shift")
            machine.send_chars("nihao")
            wait_for_input('.preedit | test("^ni.?hao$|^你好$")')
            machine.send_chars(" ")
            wait_for_input('.text == "aBc你好" and .preedit == ""')
            machine.send_key("meta_l-spc")
            machine.send_key("d")
            wait_for_input('.text == "aBc你好d" and .preedit == ""')
            machine.send_key("ret")
            machine.wait_until_succeeds(machine.session_query("test -s /run/user/1000/ime-result"), timeout=30)
            entered = user(machine, "cat /run/user/1000/ime-result").strip()
        assert entered == "aBc你好d", entered
        user(machine, controller + "SetConfig sv fcitx://config/addon/pinyin 'a{sv}' 1 PageSize s 9")
        user(machine, controller + "Save")
        machine.wait_until_succeeds(
            machine.session_query(
                "test ! -L ~/.config/fcitx5/profile && grep -Fx PageSize=9 ~/.config/fcitx5/conf/pinyin.conf && "
                "test -s ~/.local/share/fcitx5/pinyin/user.dict && test -s ~/.local/share/fcitx5/pinyin/user.history"
            ),
            timeout=30,
        )

    def exercise_identity(machine):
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
        user(
            machine,
            "git init ${identityDirectory}/repo && cd ${identityDirectory}/repo && "
            "git signing && git commit --allow-empty -m 'Declared GPG identity' && git verify-commit HEAD",
        )
        user(machine, "cp /etc/ssh/gpg.github." + keys["github"]["keyid"] + ".pub ${identityDirectory}/previous.pub")
        identity_fixture(machine, "rotate")
        machine.succeed("systemctl restart site-identity.service")
        identity_ready(machine, retained=("github", "gitlab"))
        assert (
            user(
                machine,
                "ssh -n -F /dev/null -o BatchMode=yes -o IdentitiesOnly=yes "
                "-o StrictHostKeyChecking=accept-new -i ${identityDirectory}/previous.pub desktop@localhost whoami",
            ).strip()
            == "desktop"
        )
        for purpose in ("github", "gitlab"):
            user(machine, "gpg-connect-agent " + shlex.quote("KEYATTR " + keys[purpose]["keygrip"] + " Use-for-ssh: false") + " /bye")
        identity_ready(machine)
        user(machine, "cd ${identityDirectory}/repo && git commit --allow-empty -m 'Updated SSH identity' && git verify-commit HEAD")

    def assert_kconfig_links(machine):
        for name in ("kdeglobals", "kwalletrc"):
            link = f"/home/desktop/.config/{name}"
            backing = "/persist" + link
            user(machine, f"test -L {link} && test -f {backing} && test -w {backing} && test {link} -ef {backing}")

    def assert_initial_gtk_settings(machine):
        machine.succeed("journalctl --sync")
        for account in ("sddm", "desktop"):
            _, _, uid, _, _, home, _ = machine.succeed(f"getent passwd {account}").strip().split(":")
            journal = machine.succeed(
                f"journalctl -b --no-pager -o json _UID={uid} USER_UNIT=systemd-tmpfiles-setup.service "
                "JOB_TYPE=start --output-fields=JOB_ID,USER_INVOCATION_ID,JOB_RESULT"
            )
            jobs = [json.loads(line) for line in journal.splitlines()]
            assert jobs and not jobs[0].get("JOB_RESULT"), (account, jobs)
            first = jobs[0]
            results = [
                job["JOB_RESULT"] for job in jobs
                if job.get("JOB_RESULT") and job["JOB_ID"] == first["JOB_ID"]
                and job["USER_INVOCATION_ID"] == first["USER_INVOCATION_ID"]
            ]
            assert results == ["done"], (account, jobs)
            machine.succeed(
                f"cd {shlex.quote(home)}/.config/gtk-2.0 && test -f gtkrc && test ! -L gtkrc && "
                f"test \"$(stat -c %u:%a gtkrc)\" = {uid}:600 && cmp /etc/gtk-2.0/gtkrc gtkrc"
            )

    def exercise_persistence(machine):
        machine.wait_for_unit("persist.mount")
        machine.wait_for_unit("home-manager-desktop.service")
        status, detail = machine.execute("test -d /run/current-system/sw/share/icons/breeze_cursors/cursors")
        assert status in (0, 1), (status, detail)
        checks.expect(status == 0, "cursor")
        machine.succeed(
            "test \"$(cat /proc/sys/kernel/io_uring_disabled)\" = 1 && "
            "test \"$(cat /run/secrets/vm-smoke)\" = synthetic-sops-ready && "
            "/run/wrappers/bin/sudo --version | grep -qi sudo-rs"
        )
        machine.succeed(r"uname -r | grep -E '^${swayKernelPrefix}\.' && modprobe vboxdrv && test -c /dev/vboxdrv")

        login_session(machine, screenshot="sddm-" + machine.name)
        assert_initial_gtk_settings(machine)
        machine.wait_until_succeeds(
            machine.session_query("printf 'wallet-fixture' | timeout 20 secret-tool store --label=Desktop-test purpose desktop-test"),
            timeout=60,
        )
        assert user(machine, "timeout 15 secret-tool lookup purpose desktop-test").strip() == "wallet-fixture"

        user(
            machine,
            "cd ~/.config/gtk-2.0 && test -w gtkrc && "
            "tmp=$(mktemp ./gtkrc.XXXXXX) && "
            "sed '/^gtk-font-name=/d' gtkrc > \"$tmp\" && "
            "printf '\\ngtk-font-name=\"Noto Sans 12\"\\n' >> \"$tmp\" && mv \"$tmp\" gtkrc",
        )
        for key, default in (("font", "Noto Sans,10,"), ("fixed", "Sarasa Term SC,11,")):
            value = user(machine, f"kreadconfig6 --file kdeglobals --group General --key {key}")
            checks.expect(value.startswith(default), "fonts", (key, value))
        user(machine, "kwriteconfig6 --file ~/.config/kdeglobals --group General --key font 'Noto Sans,12,-1,5,50,0,0,0,0,0'")
        assert_kconfig_links(machine)
        user(
            machine,
            "kwriteconfig6 --file /home/desktop/.config/kdeglobals --group VMTest --key State first-login && "
            "grep -Fx State=first-login /persist/home/desktop/.config/kdeglobals",
        )

        exercise_qt_input(machine)
        exercise_identity(machine)

        machine.wait_until_succeeds(
            machine.session_query("nmcli -g 802-11-wireless.ssid connection show synthetic-baseline | grep -Fx synthetic-baseline"),
            timeout=60,
        )
        machine.wait_until_succeeds("nmcli -t -f DEVICE,TYPE device | grep '^wlan0:wifi$'", timeout=60)
        user(
            machine,
            "nmcli connection add type wifi con-name synthetic-saved ifname wlan0 "
            "ssid synthetic-saved wifi-sec.key-mgmt wpa-psk wifi-sec.psk synthetic-passphrase-2",
        )
        machine.succeed("test $(stat -c %a /persist/etc/NetworkManager/system-connections/synthetic-saved.nmconnection) = 600")

        learned = machine.succeed(learned_files)
        # Recreate the home link as an ephemeral root would, while keeping
        # its existing persistent data. Atomic writes must survive reboot.
        machine.succeed("test -L /home/desktop/.config/kdeglobals && rm /home/desktop/.config/kdeglobals")
        boot_id = machine.succeed("cat /proc/sys/kernel/random/boot_id").strip()
        power_menu["confirm"](machine, user, visible, "Reboot", shortcut=True)
        machine.machine.connected = False
        machine.wait_for_unit("display-manager.service", timeout=180)
        assert machine.succeed("cat /proc/sys/kernel/random/boot_id").strip() != boot_id

        login_session(machine)
        assert user(machine, "timeout 15 secret-tool lookup purpose desktop-test").strip() == "wallet-fixture"
        assert_kconfig_links(machine)
        assert user(machine, "kreadconfig6 --file kdeglobals --group VMTest --key State").strip() == "first-login"
        assert user(machine, "kreadconfig6 --file kdeglobals --group General --key font").startswith("Noto Sans,12,")
        user(machine, "grep -Fx 'gtk-font-name=\"Noto Sans 12\"' ~/.config/gtk-2.0/gtkrc")
        font = user(machine, "kreadconfig6 --file gtk-3.0/settings.ini --group Settings --key gtk-font-name").strip()
        checks.expect(font == "Noto Sans 10", "fonts", font)
        user(
            machine,
            "kwriteconfig6 --file /home/desktop/.config/kdeglobals --group VMTest --key State after-reboot && "
            "grep -Fx State=after-reboot /persist/home/desktop/.config/kdeglobals",
        )
        machine.wait_until_succeeds(machine.session_query("busctl --user status org.fcitx.Fcitx5"))
        assert '"PageSize" s "9"' in user(machine, controller + "GetConfig s fcitx://config/addon/pinyin")
        user(machine, "grep -Fx PageSize=9 ~/.config/fcitx5/conf/pinyin.conf")
        assert learned == machine.succeed(learned_files)
        assert "hostname override.example" in user(machine, "ssh -G fixture")
        identity_ready(machine)
        user(
            machine,
            "cd ${identityDirectory}/repo && git verify-commit HEAD && "
            "git commit --allow-empty -m 'Identity after reboot' && git verify-commit HEAD",
        )
        machine.wait_until_succeeds(
            machine.session_query("nmcli -g 802-11-wireless.ssid connection show synthetic-baseline | grep -Fx synthetic-baseline"),
            timeout=60,
        )
        assert user(machine, "nmcli -g 802-11-wireless.ssid connection show synthetic-saved").strip() == "synthetic-saved"
        machine.wait_until_succeeds(
            "test \"$(nmcli -s -g 802-11-wireless-security.psk connection show synthetic-saved)\" = synthetic-passphrase-2",
            timeout=30,
        )

    def encrypted_boot(machine):
        def efi_flag(name):
            variable = f"/sys/firmware/efi/efivars/{name}-8be4df61-93ca-11d2-aa0d-00e098032b8c"
            # efivarfs prefixes the one-byte value with four attribute bytes.
            return int(machine.succeed(f"od -An -j4 -tu1 {variable}"))

        def verify_ukis(sbctl):
            images = json.loads(machine.succeed(f"{sbctl} verify --json /boot/EFI/Linux/*.efi"))
            assert images and all(image["is_signed"] == 1 for image in images), images

        assert efi_flag("SetupMode") == 1
        machine.succeed("touch /var/lib/ephemeral-root-canary")
        sbctl = "sbctl --config /run/current-system/specialisation/boot-luks/etc/sbctl/sbctl.conf"
        machine.succeed("install -d -m 0700 /persist/etc/secureboot && ln -sfn /persist/etc/secureboot /etc/secureboot")
        machine.succeed(f"{sbctl} create-keys")
        machine.succeed("printf synthetic-disk-passphrase | cryptsetup luksFormat -q --type luks2 --iter-time=1 /dev/vdc -")
        machine.succeed("printf synthetic-disk-passphrase | cryptsetup luksOpen --key-file - /dev/vdc cryptroot")
        machine.succeed("mkfs.btrfs /dev/mapper/cryptroot && mkdir -p /mnt && mount -o compress=zstd /dev/mapper/cryptroot /mnt")
        machine.succeed("btrfs subvolume create /mnt/persist && btrfs subvolume create /mnt/nix")
        machine.succeed("nix-env -p /nix/var/nix/profiles/system --set \"$(readlink -f /run/current-system/specialisation/boot-luks)\"")

        # QEMU overlays the host store at /nix/store. The bootloader image supplies
        # the Nix database and system profile under /nix/var.
        machine.succeed("systemctl stop nix-daemon.socket nix-daemon.service")
        machine.succeed("rsync -aHAXx /nix/var /mnt/nix/ && rsync -aHAXx /persist/ /mnt/persist/")
        machine.succeed("umount /mnt && cryptsetup close cryptroot")

        machine.succeed("rm -rf /boot/EFI/nixos && /nix/var/nix/profiles/system/bin/switch-to-configuration boot")
        verify_ukis(sbctl)
        machine.succeed(f"{sbctl} enroll-keys --yes-this-might-brick-my-machine")
        machine.succeed("sync")
        machine.crash()
        machine.start()
        # Enter the passphrase through the graphical console's keyboard.
        visible(machine, r"(?i)passphrase|password|unlock", timeout=180)
        machine.screenshot("boot-plymouth-breeze-unlock")
        machine.send_chars("synthetic-disk-passphrase", delay=timedelta(milliseconds=150))
        machine.send_key("ret")
        machine.wait_for_unit("display-manager.service", timeout=180)
        assert efi_flag("SecureBoot") == 1
        verify_ukis("sbctl")
        assert machine.succeed("findmnt -n -o FSTYPE /").strip() == "tmpfs"
        for mount in ("/persist", "/nix"):
            source = machine.succeed(f"findmnt -n -o FSTYPE,SOURCE {mount}").split()
            assert source == ["btrfs", f"/dev/mapper/cryptroot[{mount}]"], source
        machine.succeed("test ! -e /var/lib/ephemeral-root-canary")
        machine.succeed("test /nix/var/nix/profiles/system -ef /run/current-system && nix-store -q --hash /run/current-system")
        machine.succeed("test /var/lib/sops-nix/keys.txt -ef /persist/var/lib/sops-nix/keys.txt")
        assert machine.succeed("cat /run/secrets/vm-smoke").strip() == "synthetic-sops-ready"
        login_session(machine)
        assert_kconfig_links(machine)
        assert user(machine, "kreadconfig6 --file kdeglobals --group VMTest --key State").strip() == "after-reboot"
        identity_ready(machine)
        machine.screenshot("boot-unlocked-sway")
        power_menu["confirm"](machine, user, visible, "Power off", shortcut=True)
        machine.wait_for_shutdown(timeout=timedelta(seconds=120))

    machine = gui["Desktop"](sway)
    try:
        with subtest("Boot and persistence"):
            machine.start(allow_reboot=True)
            exercise_persistence(machine)
            encrypted_boot(machine)
    except Exception as error:
        runtime["collect_failure"](
            error,
            [
                (machine, "home", "journalctl -b -u home-manager-desktop.service -n 80 --no-pager"),
                (machine, "session", "journalctl _UID=1000 -n 100 --no-pager"),
                (
                    machine,
                    "identity",
                    "journalctl -b -u site-identity -u sshd -n 80 --no-pager; "
                    + machine.session_query(
                        "systemctl --user status site-gpg-ssh-identities.service site-gpg-ssh-identities.path; "
                        "journalctl --user -u site-gpg-ssh-identities.service -n 80 --no-pager"
                    ),
                ),
            ],
            [machine],
        )
        raise
    finally:
        if machine.booted and machine.connected:
            with runtime["cleanup_step"]("idle control"):
                machine.resume_idle()
        with runtime["cleanup_step"]("shutdown"):
            machine.shutdown()
  '';
}
