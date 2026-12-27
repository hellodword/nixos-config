{
  config,
  lib,
  pkgs,
  nixosConfig,
  ...
}:
let
  bwrap = import ../nix/bwrap.nix { inherit pkgs; };
  apps = (nixosConfig.site.apps.enable or false) && !(config.site.apps.firefoxOnly or false);
  firefoxEnabled = (nixosConfig.site.apps.enable or false) || (config.site.apps.firefoxOnly or false);
  productivity = nixosConfig.site.productivity.enable or false;
  kdeconnectIndicator = apps && (nixosConfig.site.desktop.enable or false);
  kdeconnectBinaries = [
    "kdeconnect-app"
    "kdeconnect-cli"
    "kdeconnect-handler"
    "kdeconnect-indicator"
    "kdeconnect-sms"
    "kdeconnectd"
  ];
  etcSource = name: toString (nixosConfig.environment.etc.${name}.source or "");
  desktopSandboxResources = pkgs.writeText "desktop-sandbox-resources" (
    lib.concatStringsSep "\n" (
      [
        (etcSource "fonts")
        (etcSource "gtk-2.0/gtkrc")
        (etcSource "xdg/gtk-3.0/settings.ini")
        (etcSource "xdg/gtk-4.0/settings.ini")
        (etcSource "xdg/kdeglobals")
      ]
      ++ map toString (nixosConfig.fonts.packages or [ ])
      ++ map toString (nixosConfig.fonts.fontconfig.confPackages or [ ])
    )
  );
  cursorPackage =
    if (config.home.pointerCursor.enable or false) then
      (config.home.pointerCursor.package or null)
    else
      null;
  chromiumPolicySource =
    nixosConfig.environment.etc."chromium/policies/managed/extra.json".source or null;
  desktopStorePaths = [
    desktopSandboxResources
    pkgs.kdePackages.breeze-icons
    pkgs.adwaita-icon-theme
  ]
  ++ lib.optional (cursorPackage != null) cursorPackage;
  desktopRoBinds = [
    "/run/current-system"
    "/etc/fonts"
    "/etc/xdg"
    "/etc/static/xdg"
    "/etc/profiles"
    "$HOME/.config/fontconfig"
    "$HOME/.config/gtk-2.0"
    "$HOME/.config/gtk-3.0"
    "$HOME/.config/gtk-4.0"
    "$HOME/.config/kdeglobals"
    "$HOME/.config/dconf"
  ];
  basicDesktopDbus = {
    portal = true;
    talk = [
      "org.fcitx.Fcitx5"
      "org.freedesktop.Notifications"
    ];
  };
  secretDesktopDbus = {
    portal = true;
    talk = [
      "org.fcitx.Fcitx5"
      "org.freedesktop.Notifications"
      "org.freedesktop.secrets"
    ];
  };
  firefoxDbus = basicDesktopDbus // {
    own = [
      "org.mozilla.firefox.*"
      "org.mpris.MediaPlayer2.firefox.*"
    ];
  };
  chromeDbus = secretDesktopDbus // {
    own = [ "org.mpris.MediaPlayer2.chromium.*" ];
  };
  withWrappedOverrides =
    overrides:
    lib.foldlAttrs (
      acc: name: value:
      acc
      // {
        ${name} = value;
        ".${name}-wrapped" = value;
      }
    ) { } overrides;

  firefox = bwrap.wrapDesktop {
    package = config.programs.firefox.finalPackage;
    binaries = [ "firefox" ];
    appId = "org.mozilla.firefox";
    network = true;
    disableUserns = false;
    waylandSocket = true;
    audioSocket = true;
    gpuDevices = true;
    extraEnvironment.MOZ_ENABLE_WAYLAND = "1";
    dbus = firefoxDbus;
    roBinds = desktopRoBinds;
    rwBinds = [
      "$HOME/.config/mozilla/firefox"
      "$HOME/.cache/mozilla/firefox"
      "$HOME/Downloads"
    ];
    storePaths = desktopStorePaths;
  };
  firefoxDirectBackend = bwrap {
    package = config.programs.firefox.finalPackage;
    name = "firefox";
    executable = "firefox";
    mode = "scoped";
    appId = "org.mozilla.firefox.direct";
    network = true;
    disableUserns = false;
    waylandSocket = true;
    audioSocket = true;
    gpuDevices = true;
    passEnvironment = [
      "TZ"
      "XDG_CACHE_HOME"
    ];
    extraEnvironment = {
      MOZ_ENABLE_WAYLAND = "1";
      TZDIR = "${pkgs.tzdata}/share/zoneinfo";
    };
    dbus = firefoxDbus;
    roBinds = desktopRoBinds ++ [ "/etc/localtime" ];
    rwBinds = [
      "$HOME/.config/mozilla/firefox-direct"
      "$HOME/.cache/mozilla/firefox-direct"
      "$HOME/Downloads"
    ];
    storePaths = desktopStorePaths ++ [ pkgs.tzdata ];
  };

  chromeRoBinds = desktopRoBinds ++ [
    "/etc/chromium"
    "/etc/static/chromium"
    "$HOME/dev"
  ];
  chromeStorePaths =
    desktopStorePaths ++ lib.optional (chromiumPolicySource != null) chromiumPolicySource;
  chrome = bwrap.wrapDesktop {
    package = pkgs.google-chrome;
    binaries = [ "google-chrome" ];
    optionalBinaries = [ "google-chrome-stable" ];
    appId = "com.google.Chrome";
    network = true;
    disableUserns = false;
    waylandSocket = true;
    audioSocket = true;
    gpuDevices = true;
    extraArgs = [ "--password-store=gnome-libsecret" ];
    extraEnvironment.NIXOS_OZONE_WL = "1";
    dbus = chromeDbus;
    roBinds = chromeRoBinds;
    rwBinds = [
      "$HOME/.config/google-chrome"
      "$HOME/.cache/google-chrome"
      "$HOME/.pki"
      "$HOME/Downloads"
      "$HOME/Documents"
      "$HOME/Pictures"
      "$HOME/share"
    ];
    storePaths = chromeStorePaths;
  };
  chromeDirectBackend = bwrap {
    package = pkgs.google-chrome;
    name = "google-chrome";
    executable = "google-chrome";
    mode = "scoped";
    appId = "com.google.Chrome.direct";
    network = true;
    disableUserns = false;
    waylandSocket = true;
    audioSocket = true;
    gpuDevices = true;
    extraArgs = [ "--password-store=gnome-libsecret" ];
    passEnvironment = [ "TZ" ];
    extraEnvironment = {
      NIXOS_OZONE_WL = "1";
      TZDIR = "${pkgs.tzdata}/share/zoneinfo";
    };
    dbus = chromeDbus;
    roBinds = chromeRoBinds ++ [ "/etc/localtime" ];
    rwBinds = [
      "$HOME/.config/google-chrome-direct"
      "$HOME/.cache/google-chrome-direct"
      "$HOME/.pki"
      "$HOME/Downloads"
      "$HOME/Documents"
      "$HOME/Pictures"
      "$HOME/share"
    ];
    storePaths = chromeStorePaths ++ [ pkgs.tzdata ];
  };

  kdeconnectRwBinds = [
    "$HOME/.config/kdeconnect"
    "$HOME/.local/share/kdeconnect"
    "$HOME/Downloads"
    "$HOME/share"
  ];
  kdeconnect = bwrap.wrapDesktop {
    package = pkgs.kdePackages.kdeconnect-kde;
    binaries = kdeconnectBinaries;
    # symlinkJoin also exports the executables behind Nixpkgs' Qt launchers.
    optionalBinaries = map (name: ".${name}-wrapped") kdeconnectBinaries;
    optionalLibexecBinaries = [ "kdeconnectd" ];
    appId = "org.kde.kdeconnect.app";
    network = false;
    waylandSocket = true;
    gpuDevices = true;
    audioSocket = false;
    dbus = {
      portal = true;
      talk = [
        "org.fcitx.Fcitx5"
        "org.freedesktop.Notifications"
        "org.kde.kdeconnect"
        "org.kde.kdeconnect.*"
      ];
    };
    roBinds = desktopRoBinds;
    rwBinds = kdeconnectRwBinds;
    storePaths = desktopStorePaths;
    binaryOverrides = withWrappedOverrides {
      kdeconnectd = {
        appId = "org.kde.kdeconnect.daemon";
        network = true;
        waylandSocket = true;
        audioSocket = true;
        gpuDevices = false;
        dbus = {
          portal = true;
          talk = [
            "org.freedesktop.Notifications"
            "org.mpris.MediaPlayer2.*"
          ];
          own = [
            "org.kde.kdeconnect"
            "org.kde.kdeconnect.*"
          ];
        };
        rwBinds = kdeconnectRwBinds;
      };
      kdeconnect-indicator = {
        appId = "org.kde.kdeconnect.indicator";
        network = false;
        waylandSocket = true;
        gpuDevices = true;
        audioSocket = false;
        dbus = {
          portal = true;
          talk = [
            "org.fcitx.Fcitx5"
            "org.freedesktop.Notifications"
            "org.kde.StatusNotifierWatcher"
            "org.kde.kdeconnect"
            "org.kde.kdeconnect.*"
          ];
          own = [
            "org.kde.kdeconnect-indicator"
            "org.kde.StatusNotifierItem.*"
          ];
        };
        rwBinds = kdeconnectRwBinds;
      };
      kdeconnect-cli = {
        appId = "org.kde.kdeconnect.cli";
        network = false;
        waylandSocket = false;
        gpuDevices = false;
        audioSocket = false;
        roBinds = [ "/etc/localtime" ];
        rwBinds = [
          "$HOME/Downloads"
          "$HOME/share"
        ];
        storePaths = [ pkgs.tzdata ];
        dbus = {
          talk = [
            "org.kde.kdeconnect"
            "org.kde.kdeconnect.*"
          ];
        };
      };
    };
  };

  directBrowser =
    {
      name,
      backend,
      command,
      preLaunch ? "",
    }:
    (pkgs.writeShellScriptBin name ''
      dns=()
      while [[ "''${1:-}" == --dns ]]; do
        if [[ $# -lt 2 ]]; then
          echo 'Usage: ${name} [--dns SERVER]... [--] [browser arguments...]' >&2
          exit 2
        fi
        dns+=(--dns "$2")
        shift 2
      done
      if [[ "''${1:-}" == -- ]]; then shift; fi
      # Keep one process owner for the profile and its DNS lifetime.
      exec 9>"''${XDG_RUNTIME_DIR:?}/${name}.lock"
      if ! ${pkgs.util-linux}/bin/flock --nonblock 9; then
        message='${name} is running; close its window before starting another DNS environment.'
        if [[ ! -t 2 ]]; then
          ${pkgs.libnotify}/bin/notify-send -u normal "${name}" "$message" || true
        fi
        echo "$message" >&2
        exit 1
      fi
      ${preLaunch}
      /run/current-system/sw/bin/net direct "''${dns[@]}" -- ${command} "$@" || {
        status=$?
        if [[ ! -t 2 ]]; then
          ${pkgs.libnotify}/bin/notify-send -u critical "${name}" "Failed to launch excluded browser (exit $status)." || true
        fi
        exit "$status"
      }
    '').overrideAttrs
      (old: {
        passthru = (old.passthru or { }) // {
          unwrapped = backend;
        };
      });
in
{
  config = lib.mkIf (firefoxEnabled || productivity) {
    assertions = [
      {
        assertion = !(nixosConfig.programs.firejail.enable or false);
        message = "Desktop application sandboxes use unprivileged Bubblewrap; disable programs.firejail.enable.";
      }
    ];
    services.kdeconnect = lib.mkIf kdeconnectIndicator {
      enable = true;
      indicator = true;
      package = kdeconnect;
    };
    systemd.user.services.kdeconnect = lib.mkIf kdeconnectIndicator {
      Unit = {
        Wants = [ "xdg-desktop-portal.service" ];
        After = [ "xdg-desktop-portal.service" ];
      };
    };
    systemd.user.services.kdeconnect-indicator = lib.mkIf kdeconnectIndicator {
      Unit = {
        Wants = [
          "kdeconnect.service"
          "xdg-desktop-portal.service"
        ];
        After = [
          "kdeconnect.service"
          "xdg-desktop-portal.service"
        ];
      };
    };
    xdg.configFile."autostart/org.kde.kdeconnect.daemon.desktop" = lib.mkIf kdeconnectIndicator {
      text = ''
        [Desktop Entry]
        Type=Application
        Name=KDE Connect
        Hidden=true
      '';
    };
    home.packages =
      lib.optionals firefoxEnabled [
        firefox
        (pkgs.writeShellScriptBin "firefox-origin" ''
          exec ${firefox}/bin/firefox --no-remote -P origin "$@"
        '')
      ]
      ++ lib.optionals apps (
        [
          chrome
        ]
        ++ lib.optional (!kdeconnectIndicator) kdeconnect
        ++ [
          (bwrap.wrapDesktop {
            package = pkgs.bitwarden-desktop;
            binaries = [ "bitwarden" ];
            appId = "com.bitwarden.desktop";
            network = true;
            disableUserns = false;
            xwayland = true;
            gpuDevices = true;
            extraArgs = [
              "--ozone-platform=x11"
              "--password-store=gnome-libsecret"
            ];
            dbus = secretDesktopDbus;
            roBinds = desktopRoBinds;
            rwBinds = [
              "$HOME/.config/Bitwarden"
              "$HOME/Downloads"
            ];
            storePaths = desktopStorePaths;
          })
          (bwrap {
            package = pkgs.bitwarden-cli;
            name = "bw";
            executable = "bw";
            mode = "scoped";
            network = true;
            secretEnvironment = [ "BW_SESSION" ];
            rwBinds = [
              "$HOME/.config/Bitwarden CLI"
              "$HOME/Downloads"
            ];
          })
          (bwrap.wrapDesktop {
            package = config.programs.mpv.finalPackage;
            binaries = [ "mpv" ];
            optionalBinaries = [
              "umpv"
              "mpv_identify.sh"
            ];
            appId = "io.mpv.Mpv";
            network = true;
            waylandSocket = true;
            audioSocket = true;
            gpuDevices = true;
            dbus = basicDesktopDbus // {
              own = [ "org.mpris.MediaPlayer2.mpv.*" ];
            };
            roBinds = desktopRoBinds ++ [
              "$HOME/dev"
              "$PWD"
            ];
            rwBinds = [
              "$HOME/.config/mpv"
              "$HOME/.local/state/mpv"
              "$HOME/Videos"
              "$HOME/Music"
              "$HOME/Pictures"
              "$HOME/Downloads"
              "$HOME/Documents"
              "$HOME/share"
            ];
            storePaths = desktopStorePaths;
          })
          (bwrap.wrapDesktop {
            package = pkgs.imv;
            binaries = [
              "imv"
              "imv-wayland"
            ];
            optionalBinaries = [
              "imv-dir"
              "imv-msg"
              "imv-x11"
            ];
            appId = "imv";
            network = false;
            waylandSocket = true;
            gpuDevices = true;
            roFileArgsUnder = [
              "$HOME/.gemini"
              "$HOME/.codex/generated_images"
            ];
            roBinds = desktopRoBinds ++ [
              "$HOME/dev"
              "$HOME/.config/imv"
              "$PWD"
            ];
            rwBinds = [
              "$HOME/Pictures"
              "$HOME/Downloads"
              "$HOME/Documents"
              "$HOME/share"
            ];
            storePaths = desktopStorePaths;
          })
          (bwrap.wrapDesktop {
            package = pkgs.sqlitebrowser;
            binaries = [ "sqlitebrowser" ];
            optionalBinaries = [ ".sqlitebrowser-wrapped" ];
            appId = "org.sqlitebrowser.sqlitebrowser";
            network = false;
            waylandSocket = true;
            gpuDevices = true;
            dbus = basicDesktopDbus;
            roBinds = desktopRoBinds;
            rwBinds = [
              "$HOME/.config/sqlitebrowser"
              "$HOME/Documents"
              "$HOME/Downloads"
              "$HOME/share"
              "$PWD"
            ];
            storePaths = desktopStorePaths;
          })
        ]
      )
      ++ lib.optionals (apps && (nixosConfig.site.network.enable or false)) [
        (directBrowser {
          name = "firefox-direct";
          backend = firefoxDirectBackend;
          preLaunch = ''export XDG_CACHE_HOME="$HOME/.cache/mozilla/firefox-direct"'';
          command = ''${firefoxDirectBackend}/bin/firefox --no-remote --profile "$HOME/.config/mozilla/firefox-direct"'';
        })
        (directBrowser {
          name = "google-chrome-direct";
          backend = chromeDirectBackend;
          command = ''${chromeDirectBackend}/bin/google-chrome --user-data-dir="$HOME/.config/google-chrome-direct" --disk-cache-dir="$HOME/.cache/google-chrome-direct"'';
        })
      ]
      ++ lib.optionals productivity [
        (bwrap.wrapDesktop {
          package = pkgs.libreoffice;
          binaries = [
            "libreoffice"
            "soffice"
            "swriter"
            "scalc"
            "simpress"
            "sdraw"
            "smath"
            "sbase"
            "unopkg"
          ];
          optionalBinaries = [
            "lowriter"
            "localc"
            "loimpress"
            "lodraw"
            "lomath"
            "lobase"
          ];
          appId = "org.libreoffice.LibreOffice";
          network = false;
          waylandSocket = true;
          gpuDevices = true;
          dbus = basicDesktopDbus;
          roBinds = desktopRoBinds ++ [ "$HOME/dev" ];
          rwBinds = [
            "$HOME/.config/libreoffice"
            "$HOME/Documents"
            "$HOME/Downloads"
            "$HOME/Pictures"
            "$HOME/Desktop"
            "$HOME/share"
          ];
          storePaths = desktopStorePaths;
        })
        (bwrap.wrapDesktop {
          package = pkgs.anytype;
          binaries = [ "anytype" ];
          appId = "io.anytype.anytype";
          network = true;
          disableUserns = false;
          xwayland = true;
          audioSocket = true;
          gpuDevices = true;
          extraArgs = [
            "--ozone-platform=x11"
            "--password-store=gnome-libsecret"
          ];
          dbus = secretDesktopDbus;
          roBinds = desktopRoBinds;
          rwBinds = [
            "$HOME/.config/anytype"
            "$HOME/Documents"
            "$HOME/Downloads"
          ];
          storePaths = desktopStorePaths;
        })
        (bwrap.wrapDesktop {
          package = pkgs.remmina;
          binaries = [ "remmina" ];
          optionalBinaries = [
            "remmina-file-wrapper"
            ".remmina-wrapped"
            ".remmina-file-wrapper-wrapped"
          ];
          appId = "org.remmina.Remmina";
          network = true;
          waylandSocket = true;
          audioSocket = true;
          gpuDevices = true;
          dbus = secretDesktopDbus // {
            talk = secretDesktopDbus.talk ++ [ "org.kde.StatusNotifierWatcher" ];
            own = [ "org.remmina.Remmina" ];
          };
          roBinds = desktopRoBinds ++ [ "$HOME/.ssh" ];
          rwBinds = [
            "$HOME/.config/remmina"
            "$HOME/.local/share/remmina"
            "$HOME/.config/freerdp"
            "$HOME/Downloads"
            "$HOME/share"
          ];
          storePaths = desktopStorePaths;
        })
      ];
  };
}
