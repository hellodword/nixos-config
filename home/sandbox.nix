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
  kdeconnectBinaries = lib.splitString " " "kdeconnect-app kdeconnect-cli kdeconnect-handler kdeconnect-indicator kdeconnect-sms kdeconnectd";
  loSuites = lib.splitString " " "writer calc impress draw math base";
  etcSource = name: toString (nixosConfig.environment.etc.${name}.source or "");
  desktopSandboxResources = pkgs.writeText "desktop-sandbox-resources" (
    lib.concatStringsSep "\n" (
      map etcSource [
        "fonts"
        "gtk-2.0/gtkrc"
        "xdg/gtk-3.0/settings.ini"
        "xdg/gtk-4.0/settings.ini"
        "xdg/kdeglobals"
      ]
      ++ map toString (
        (nixosConfig.fonts.packages or [ ]) ++ (nixosConfig.fonts.fontconfig.confPackages or [ ])
      )
    )
  );
  cursorPackage =
    if (config.home.pointerCursor.enable or false) then
      config.home.pointerCursor.package or null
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
  ]
  ++ map (p: "$HOME/.config/${p}") (
    lib.splitString " " "fontconfig gtk-2.0 gtk-3.0 gtk-4.0 kdeglobals dconf"
  );
  workRwBinds = [
    "$HOME/Downloads"
    "$HOME/Documents"
    "$HOME/share"
  ];
  mediaRwBinds = workRwBinds ++ [ "$HOME/Pictures" ];
  basicDesktopDbus = {
    portal = true;
    talk = [
      "org.fcitx.Fcitx5"
      "org.freedesktop.Notifications"
    ];
  };
  secretDesktopDbus = basicDesktopDbus // {
    talk = basicDesktopDbus.talk ++ [ "org.freedesktop.secrets" ];
  };
  desktopDefaults = {
    waylandSocket = true;
    gpuDevices = true;
    roBinds = desktopRoBinds;
    storePaths = desktopStorePaths;
  };
  wrapGui =
    args:
    bwrap.wrapDesktop (
      desktopDefaults // lib.optionalAttrs (args.xwayland or false) { waylandSocket = false; } // args
    );
  wrapX11Electron =
    args:
    wrapGui (
      {
        network = true;
        disableUserns = false;
        xwayland = true;
        extraArgs = [
          "--ozone-platform=x11"
          "--password-store=gnome-libsecret"
        ];
        dbus = secretDesktopDbus;
      }
      // args
    );
  mkDirectBackend =
    base:
    {
      executable,
      appId,
      rwBinds,
      passEnvironment ? [ ],
    }:
    bwrap (
      desktopDefaults
      // base
      // {
        inherit executable appId rwBinds;
        name = executable;
        mode = "scoped";
        passEnvironment = [ "TZ" ] ++ passEnvironment;
        extraEnvironment = base.extraEnvironment // {
          TZDIR = "${pkgs.tzdata}/share/zoneinfo";
        };
        roBinds = (base.roBinds or desktopRoBinds) ++ [ "/etc/localtime" ];
        storePaths = (base.storePaths or desktopStorePaths) ++ [ pkgs.tzdata ];
      }
    );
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

  firefoxProfileBinds = suffix: [
    "$HOME/.config/mozilla/firefox${suffix}"
    "$HOME/.cache/mozilla/firefox${suffix}"
    "$HOME/Downloads"
  ];
  firefoxBase = {
    package = config.programs.firefox.finalPackage;
    network = true;
    disableUserns = false;
    audioSocket = true;
    extraEnvironment.MOZ_ENABLE_WAYLAND = "1";
    dbus = basicDesktopDbus // {
      own = [
        "org.mozilla.firefox.*"
        "org.mpris.MediaPlayer2.firefox.*"
      ];
    };
  };
  firefox = wrapGui (
    firefoxBase
    // {
      binaries = [ "firefox" ];
      appId = "org.mozilla.firefox";
      rwBinds = firefoxProfileBinds "";
    }
  );
  firefoxDirectBackend = mkDirectBackend firefoxBase {
    executable = "firefox";
    appId = "org.mozilla.firefox.direct";
    passEnvironment = [ "XDG_CACHE_HOME" ];
    rwBinds = firefoxProfileBinds "-direct";
  };

  chromeProfileBinds =
    suffix:
    [
      "$HOME/.config/google-chrome${suffix}"
      "$HOME/.cache/google-chrome${suffix}"
      "$HOME/.pki"
    ]
    ++ mediaRwBinds;
  chromeBase = {
    package = pkgs.google-chrome;
    network = true;
    disableUserns = false;
    audioSocket = true;
    extraArgs = [ "--password-store=gnome-libsecret" ];
    extraEnvironment.NIXOS_OZONE_WL = "1";
    dbus = secretDesktopDbus // {
      own = [ "org.mpris.MediaPlayer2.chromium.*" ];
    };
    roBinds = desktopRoBinds ++ [
      "/etc/chromium"
      "/etc/static/chromium"
      "$HOME/dev"
    ];
    storePaths = desktopStorePaths ++ lib.optional (chromiumPolicySource != null) chromiumPolicySource;
  };
  chrome = wrapGui (
    chromeBase
    // {
      binaries = [ "google-chrome" ];
      optionalBinaries = [ "google-chrome-stable" ];
      appId = "com.google.Chrome";
      rwBinds = chromeProfileBinds "";
    }
  );
  chromeDirectBackend = mkDirectBackend chromeBase {
    executable = "google-chrome";
    appId = "com.google.Chrome.direct";
    rwBinds = chromeProfileBinds "-direct";
  };

  kdeconnectTalk = [
    "org.kde.kdeconnect"
    "org.kde.kdeconnect.*"
  ];
  kdeconnect = wrapGui {
    package = pkgs.kdePackages.kdeconnect-kde;
    binaries = kdeconnectBinaries;
    optionalBinaries = map (name: ".${name}-wrapped") kdeconnectBinaries;
    optionalLibexecBinaries = [ "kdeconnectd" ];
    appId = "org.kde.kdeconnect.app";
    dbus = basicDesktopDbus // {
      talk = basicDesktopDbus.talk ++ kdeconnectTalk;
    };
    rwBinds = [
      "$HOME/.config/kdeconnect"
      "$HOME/.local/share/kdeconnect"
      "$HOME/Downloads"
      "$HOME/share"
    ];
    binaryOverrides = withWrappedOverrides {
      kdeconnectd = {
        appId = "org.kde.kdeconnect.daemon";
        network = true;
        audioSocket = true;
        gpuDevices = false;
        dbus = {
          portal = true;
          talk = [
            "org.freedesktop.Notifications"
            "org.mpris.MediaPlayer2.*"
          ];
          own = kdeconnectTalk;
        };
      };
      kdeconnect-indicator = {
        appId = "org.kde.kdeconnect.indicator";
        dbus = basicDesktopDbus // {
          talk = basicDesktopDbus.talk ++ [ "org.kde.StatusNotifierWatcher" ] ++ kdeconnectTalk;
          own = [
            "org.kde.kdeconnect-indicator"
            "org.kde.StatusNotifierItem.*"
          ];
        };
      };
      kdeconnect-cli = {
        appId = "org.kde.kdeconnect.cli";
        waylandSocket = false;
        gpuDevices = false;
        roBinds = [ "/etc/localtime" ];
        rwBinds = [
          "$HOME/Downloads"
          "$HOME/share"
        ];
        storePaths = [ pkgs.tzdata ];
        dbus.talk = kdeconnectTalk;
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
      exec 9>"''${XDG_RUNTIME_DIR:?}/${name}.lock"
      if ! ${pkgs.util-linux}/bin/flock --nonblock 9; then
        message='${name} is running; close its window before starting another DNS environment.'
        [[ -t 2 ]] || ${pkgs.libnotify}/bin/notify-send -u normal "${name}" "$message" || true
        echo "$message" >&2
        exit 1
      fi
      ${preLaunch}
      /run/current-system/sw/bin/net direct "''${dns[@]}" -- ${command} "$@" || {
        status=$?
        [[ -t 2 ]] || ${pkgs.libnotify}/bin/notify-send -u critical "${name}" "Failed to launch excluded browser (exit $status)." || true
        exit "$status"
      }
    '').overrideAttrs
      (old: {
        passthru = (old.passthru or { }) // {
          unwrapped = backend;
        };
      });
  afterUnits =
    deps:
    lib.mkIf kdeconnectIndicator {
      Wants = deps;
      After = deps;
    };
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
    systemd.user.services.kdeconnect.Unit = afterUnits [ "xdg-desktop-portal.service" ];
    systemd.user.services.kdeconnect-indicator.Unit = afterUnits [
      "kdeconnect.service"
      "xdg-desktop-portal.service"
    ];
    xdg.configFile."autostart/org.kde.kdeconnect.daemon.desktop" = lib.mkIf kdeconnectIndicator {
      text = "[Desktop Entry]\nType=Application\nName=KDE Connect\nHidden=true\n";
    };
    home.packages =
      lib.optionals firefoxEnabled [
        firefox
        (pkgs.writeShellScriptBin "firefox-origin" ''
          exec ${firefox}/bin/firefox --no-remote -P origin "$@"
        '')
      ]
      ++ lib.optionals apps (
        [ chrome ]
        ++ lib.optional (!kdeconnectIndicator) kdeconnect
        ++ [
          (wrapX11Electron {
            package = pkgs.bitwarden-desktop;
            binaries = [ "bitwarden" ];
            appId = "com.bitwarden.desktop";
            rwBinds = [
              "$HOME/.config/Bitwarden"
              "$HOME/Downloads"
            ];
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
          (wrapGui {
            package = config.programs.mpv.finalPackage;
            binaries = [ "mpv" ];
            optionalBinaries = [
              "umpv"
              "mpv_identify.sh"
            ];
            appId = "io.mpv.Mpv";
            network = true;
            audioSocket = true;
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
            ]
            ++ mediaRwBinds;
          })
          (wrapGui {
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
            roFileArgsUnder = [
              "$HOME/.gemini"
              "$HOME/.codex/generated_images"
            ];
            roBinds = desktopRoBinds ++ [
              "$HOME/dev"
              "$HOME/.config/imv"
              "$PWD"
            ];
            rwBinds = mediaRwBinds;
          })
          (wrapGui {
            package = pkgs.sqlitebrowser;
            binaries = [ "sqlitebrowser" ];
            optionalBinaries = [ ".sqlitebrowser-wrapped" ];
            appId = "org.sqlitebrowser.sqlitebrowser";
            dbus = basicDesktopDbus;
            rwBinds = [
              "$HOME/.config/sqlitebrowser"
              "$PWD"
            ]
            ++ workRwBinds;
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
        (wrapGui {
          package = pkgs.libreoffice;
          binaries = [
            "libreoffice"
            "soffice"
            "unopkg"
          ]
          ++ map (s: "s${s}") loSuites;
          optionalBinaries = map (s: "lo${s}") loSuites;
          appId = "org.libreoffice.LibreOffice";
          dbus = basicDesktopDbus;
          roBinds = desktopRoBinds ++ [ "$HOME/dev" ];
          rwBinds = [
            "$HOME/.config/libreoffice"
            "$HOME/Desktop"
          ]
          ++ mediaRwBinds;
        })
        (wrapX11Electron {
          package = pkgs.anytype;
          binaries = [ "anytype" ];
          appId = "io.anytype.anytype";
          audioSocket = true;
          rwBinds = [
            "$HOME/.config/anytype"
            "$HOME/Documents"
            "$HOME/Downloads"
          ];
        })
        (wrapGui {
          package = pkgs.remmina;
          binaries = [ "remmina" ];
          optionalBinaries = lib.splitString " " "remmina-file-wrapper .remmina-wrapped .remmina-file-wrapper-wrapped";
          appId = "org.remmina.Remmina";
          network = true;
          audioSocket = true;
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
        })
      ];
  };
}
