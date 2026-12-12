{
  config,
  lib,
  pkgs,
  nixosConfig,
  ...
}:
let
  profiles = "${pkgs.firejail}/etc/firejail";
  wrap = import ../nix/firejail.nix { inherit pkgs; };
  swayXwayland = import ../nix/sway-xwayland.nix { inherit pkgs; };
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
  common = extra: ''
    blacklist ${nixosConfig.site.storage.persistRoot}
    whitelist /run/current-system
    include ${profiles}/whitelist-run-common.inc
    ${extra}
  '';
  profile =
    name: extra:
    pkgs.writeText "${name}.profile" (
      common extra
      + ''
        include ${profiles}/${name}.profile
      ''
    );
  desktopBus = ''
    ignore dbus-user none
    dbus-user filter
    dbus-user.talk org.fcitx.Fcitx5
    dbus-user.talk org.freedesktop.IBus
    dbus-user.talk org.freedesktop.portal.*
    dbus-user.talk org.freedesktop.Notifications
  '';
  keyring = "dbus-user.talk org.freedesktop.secrets\n";
  geminiImageRules = lib.concatStringsSep "\n" (
    lib.concatMap
      (
        dir:
        map (ext: "whitelist \${HOME}/.gemini/${dir}/*.${ext}") [
          "png"
          "jpg"
          "jpeg"
          "webp"
          "gif"
        ]
      )
      [
        "antigravity-cli/brain/*"
        "antigravity-cli/brain/*/.user_uploaded"
        "antigravity/brain/*"
        "antigravity/brain/*/.user_uploaded"
      ]
  );
  generatedProfiles = {
    firefox = profile "firefox" desktopBus;
    google-chrome = profile "google-chrome" (
      desktopBus
      + keyring
      + ''
        noblacklist ''${DOCUMENTS}
        noblacklist ''${PICTURES}
        mkdir ''${HOME}/dev
        mkdir ''${HOME}/share
        mkdir ''${HOME}/.pki
        mkdir ''${HOME}/.config/google-chrome-direct
        mkdir ''${HOME}/.cache/google-chrome-direct
        whitelist ''${HOME}/dev
        read-only ''${HOME}/dev
        whitelist ''${HOME}/share
        whitelist ''${DOCUMENTS}
        whitelist ''${PICTURES}
        whitelist ''${HOME}/.config/google-chrome-direct
        whitelist ''${HOME}/.cache/google-chrome-direct
      ''
    );
    kdeconnect = pkgs.writeText "kdeconnect.profile" (common ''
      ${desktopBus}
      dbus-user.own org.kde.kdeconnect.*
      dbus-user.own org.kde.kdeconnect-indicator
      dbus-user.talk org.kde.StatusNotifierWatcher
      dbus-system none
      caps.drop all
      nonewprivs
      noroot
      seccomp
      private-dev
      private-tmp
      private-etc @tls-ca,@x11,hosts,resolv.conf,nsswitch.conf,passwd,group,machine-id,localtime
      restrict-namespaces
      protocol unix,inet,inet6,netlink
      rmenv SSH_AUTH_SOCK
      noblacklist ''${HOME}/.config/kdeconnect
      mkdir ''${HOME}/.config/kdeconnect
      mkdir ''${DOWNLOADS}
      mkdir ''${HOME}/share
      whitelist ''${HOME}/.config/kdeconnect
      whitelist ''${DOWNLOADS}
      whitelist ''${HOME}/share
      include ${profiles}/whitelist-common.inc
      include ${profiles}/whitelist-runuser-common.inc
      include ${profiles}/whitelist-var-common.inc
      include ${profiles}/disable-common.inc
      include ${profiles}/disable-programs.inc
      blacklist ''${HOME}/.ssh
      blacklist ''${HOME}/.gnupg
      blacklist ''${HOME}/.codex
      blacklist ''${HOME}/dev
      blacklist /var/run/docker.sock
      blacklist /run/docker.sock
    '');
    bitwarden = profile "bitwarden" (desktopBus + keyring);
    bitwarden-cli = pkgs.writeText "bitwarden-cli.profile" ''
      blacklist ${nixosConfig.site.storage.persistRoot}
      noblacklist ''${HOME}/.config/Bitwarden CLI
      mkdir ''${HOME}/.config/Bitwarden CLI
      whitelist ''${HOME}/.config/Bitwarden CLI
      whitelist ''${DOWNLOADS}
      include ${profiles}/whitelist-common.inc
      include ${profiles}/disable-common.inc
      caps.drop all
      nonewprivs
      noroot
      seccomp
      private-dev
      private-tmp
      private-etc @tls-ca
      restrict-namespaces
      protocol unix,inet,inet6
      dbus-user none
      dbus-system none
    '';
    mpv = profile "mpv" (
      desktopBus
      + ''
        mkdir ''${HOME}/dev
        mkdir ''${HOME}/share
        whitelist ''${HOME}/dev
        read-only ''${HOME}/dev
        whitelist ''${HOME}/share
      ''
    );
    feh = profile "feh" ''
      noblacklist ''${HOME}/.gemini
      mkdir ''${HOME}/dev
      mkdir ''${HOME}/share
      mkdir ''${HOME}/.codex/generated_images
      whitelist ''${HOME}/dev
      read-only ''${HOME}/dev
      whitelist ''${HOME}/share
      whitelist ''${HOME}/.codex/generated_images
      read-only ''${HOME}/.codex/generated_images
      ${geminiImageRules}
      read-only ''${HOME}/.gemini
      whitelist ''${HOME}/.config/feh
      whitelist ''${PICTURES}
      whitelist ''${DOWNLOADS}
      whitelist ''${DOCUMENTS}
      include ${profiles}/whitelist-common.inc
    '';
    sqlitebrowser = profile "sqlitebrowser" desktopBus;
    libreoffice = profile "libreoffice" ''
      ${desktopBus}
      rmenv SSH_AUTH_SOCK
      net none
      protocol unix
      ignore protocol
      ignore netfilter
      ignore noblacklist ''${HOME}/.gnupg
      blacklist ''${HOME}/.gnupg
      blacklist ''${HOME}/.ssh
      blacklist ''${HOME}/.codex
      mkdir ''${HOME}/.config/libreoffice
      mkdir ''${HOME}/share
      mkdir ''${HOME}/dev
      whitelist ''${HOME}/.config/libreoffice
      whitelist ''${DOCUMENTS}
      whitelist ''${DOWNLOADS}
      whitelist ''${PICTURES}
      whitelist ''${DESKTOP}
      whitelist ''${HOME}/share
      whitelist ''${HOME}/dev
      read-only ''${HOME}/dev
      blacklist ''${HOME}/dev/workspace/*/.secrets
      blacklist ''${HOME}/dev/workspace/*/keys.txt
      include ${profiles}/whitelist-common.inc
      include ${profiles}/whitelist-runuser-common.inc
    '';
    anytype = pkgs.writeText "anytype.profile" (
      common (
        desktopBus
        + keyring
        + ''

          noblacklist ''${HOME}/.config/anytype
          mkdir ''${HOME}/.config/anytype
          whitelist ''${HOME}/.config/anytype
          whitelist ''${DOCUMENTS}
          whitelist ''${DOWNLOADS}
          include ${profiles}/electron-common-hardened.inc.profile
          include ${profiles}/electron-common.profile
        ''
      )
    );
    remmina = profile "remmina" (
      desktopBus
      + keyring
      + ''

        dbus-user.own org.remmina.Remmina
        dbus-user.talk org.kde.StatusNotifierWatcher
        mkdir ''${HOME}/.config/remmina
        mkdir ''${HOME}/.local/share/remmina
        mkdir ''${HOME}/.config/freerdp
        noblacklist ''${HOME}/.config/freerdp
        whitelist ''${HOME}/.config/remmina
        whitelist ''${HOME}/.local/share/remmina
        whitelist ''${HOME}/.config/freerdp
        whitelist ''${HOME}/.ssh
        read-only ''${HOME}/.ssh
        whitelist ''${DOWNLOADS}
        include ${profiles}/whitelist-common.inc
      ''
    );
  };
  firefox = wrap {
    package = config.programs.firefox.finalPackage;
    binaries = [ "firefox" ];
    profile = generatedProfiles.firefox;
  };
  chrome = wrap {
    package = pkgs.google-chrome;
    arguments = [ "--password-store=gnome-libsecret" ];
    binaries = [ "google-chrome" ];
    optionalBinaries = [ "google-chrome-stable" ];
    profile = generatedProfiles.google-chrome;
  };
  kdeconnect = wrap {
    package = pkgs.kdePackages.kdeconnect-kde;
    binaries = kdeconnectBinaries;
    # symlinkJoin also exports the executables behind Nixpkgs' Qt launchers.
    optionalBinaries = map (name: ".${name}-wrapped") kdeconnectBinaries;
    optionalLibexecBinaries = [ "kdeconnectd" ];
    profile = generatedProfiles.kdeconnect;
  };
  directBrowser =
    name: command:
    pkgs.writeShellScriptBin name ''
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
      /run/current-system/sw/bin/network-exclude "''${dns[@]}" -- ${command} "$@" || {
        status=$?
        if [[ ! -t 2 ]]; then
          ${pkgs.libnotify}/bin/notify-send -u critical "${name}" "Failed to launch excluded browser (exit $status)." || true
        fi
        exit "$status"
      }
    '';
in
{
  options.site.sandbox.firejailProfiles = lib.mkOption {
    type = lib.types.attrsOf lib.types.package;
    internal = true;
    readOnly = true;
    default = generatedProfiles;
  };
  config = lib.mkIf (firefoxEnabled || productivity) {
    assertions = [
      {
        assertion = nixosConfig.programs.firejail.enable or false;
        message = "Sandboxed desktop applications require NixOS programs.firejail.enable = true.";
      }
    ];
    services.kdeconnect = lib.mkIf kdeconnectIndicator {
      indicator = true;
      package = kdeconnect;
    };
    systemd.user.services.kdeconnect-indicator = lib.mkIf kdeconnectIndicator {
      # Let the portal finish its FUSE mount before Firejail checks mounts for the indicator and XDG daemon.
      Unit = {
        Wants = [ "xdg-desktop-portal.service" ];
        After = [ "xdg-desktop-portal.service" ];
        Before = [ "app-org.kde.kdeconnect.daemon@autostart.service" ];
      };
    };
    home.packages =
      lib.optionals firefoxEnabled [
        firefox
        (pkgs.writeShellScriptBin "firefox-origin" ''
          exec ${firefox}/bin/firefox --no-remote -P origin "$@"
        '')
      ]
      ++ lib.optionals apps [
        chrome
        kdeconnect
        (wrap {
          package = swayXwayland {
            package = pkgs.bitwarden-desktop;
            binary = "bitwarden";
          };
          arguments = [ "--password-store=gnome-libsecret" ];
          binaries = [ "bitwarden" ];
          profile = generatedProfiles.bitwarden;
        })
        (wrap {
          package = pkgs.bitwarden-cli;
          binaries = [ "bw" ];
          profile = generatedProfiles.bitwarden-cli;
        })
        (wrap {
          package = config.programs.mpv.finalPackage;
          binaries = [ "mpv" ];
          optionalBinaries = [
            "umpv"
            "mpv_identify.sh"
          ];
          profile = generatedProfiles.mpv;
        })
        (wrap {
          package = pkgs.feh;
          binaries = [ "feh" ];
          profile = generatedProfiles.feh;
        })
        (wrap {
          package = pkgs.sqlitebrowser;
          binaries = [ "sqlitebrowser" ];
          profile = generatedProfiles.sqlitebrowser;
        })
      ]
      ++ lib.optionals (apps && (nixosConfig.site.network.enable or false)) [
        (directBrowser "firefox-direct" "${firefox}/bin/firefox --no-remote -P direct")
        (directBrowser "google-chrome-direct" ''${chrome}/bin/google-chrome --user-data-dir="$HOME/.config/google-chrome-direct" --disk-cache-dir="$HOME/.cache/google-chrome-direct"'')
      ]
      ++ lib.optionals productivity [
        (wrap {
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
          profile = generatedProfiles.libreoffice;
        })
        (wrap {
          package = pkgs.anytype;
          binaries = [ "anytype" ];
          arguments = [ "--password-store=gnome-libsecret" ];
          profile = generatedProfiles.anytype;
        })
        (wrap {
          package = pkgs.remmina;
          binaries = [ "remmina" ];
          optionalBinaries = [ "remmina-file-wrapper" ];
          profile = generatedProfiles.remmina;
        })
      ];
  };
}
