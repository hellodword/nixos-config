{
  config,
  lib,
  pkgs,
  userName ? null,
  ...
}:
let
  cfg = config.site.desktop;
  swayPackage = import ../../nix/sway.nix { inherit pkgs; };
  locker = import ../../nix/desktop-lock.nix { inherit pkgs; };
  userHome = config.home-manager.users.${userName};
  gtkSettings = {
    gtk-im-module = "fcitx";
    gtk-font-name = "${builtins.head config.fonts.fontconfig.defaultFonts.sansSerif} 10";
    gtk-cursor-theme-name = userHome.home.pointerCursor.name;
    gtk-cursor-theme-size = userHome.home.pointerCursor.size;
  };
  gtk2TmpfilesArgument = lib.strings.escapeC [
    " "
    "\t"
    "\n"
    "\r"
    "\\"
  ] (lib.replaceStrings [ "%" ] [ "%%" ] config.environment.etc."gtk-2.0/gtkrc".text);
  swayService = command: {
    wantedBy = [ "site-sway.target" ];
    partOf = [
      "site-sway.target"
      "graphical-session.target"
    ];
    after = [ "graphical-session.target" ];
    unitConfig.ConditionEnvironment = "XDG_CURRENT_DESKTOP=sway:X-Sway";
    serviceConfig = {
      ExecStart = command;
      Restart = "on-failure";
      RestartSec = 2;
    };
  };
  sessionMarker = pkgs.writeShellScript "site-session-marker" ''
    set -eu
    exec 9>"$XDG_RUNTIME_DIR/site-session.lock"
    ${pkgs.util-linux}/bin/flock 9
    marker="$XDG_RUNTIME_DIR/site-$2-session"
    if [[ $1 == start ]]; then
      if [[ $2 == login ]]; then
        ${pkgs.coreutils}/bin/rm -f "$XDG_RUNTIME_DIR/site-sway-session"
      fi
      echo "$INVOCATION_ID" > "$marker"
      exit 0
    fi
    [[ -f $marker && $(<"$marker") == "$INVOCATION_ID" ]] || exit 0
    ${pkgs.coreutils}/bin/rm "$marker"
    ${pkgs.systemd}/bin/systemctl --user unset-environment WAYLAND_DISPLAY SWAYSOCK DISPLAY || true
    ${lib.optionalString (config.services.dbus.implementation == "dbus") ''
      ${pkgs.dbus}/bin/dbus-update-activation-environment WAYLAND_DISPLAY= SWAYSOCK= DISPLAY= || true
    ''}
    shift 2
    ${pkgs.systemd}/bin/systemctl --user --no-block stop "$@"
  '';
  waylandSessionWrapper = pkgs.writeShellScript "wayland-session" ''
    . /etc/profile
    if [ -f ~/.profile ]; then
      source ~/.profile
    fi
    cd "$HOME"

    ${lib.optionalString config.services.displayManager.logToJournal ''
      if [ -z "''${_DID_SYSTEMD_CAT:-}" ]; then
        export _DID_SYSTEMD_CAT=1
        exec ${config.systemd.package}/bin/systemd-cat -t wayland-session "$0" "$@"
      fi
    ''}
    unset _DID_SYSTEMD_CAT

    mkdir -p "''${XDG_DATA_HOME:-$HOME/.local/share}"

    ${pkgs.systemd}/bin/systemctl --user import-environment DBUS_SESSION_BUS_ADDRESS XDG_SESSION_ID
    ${pkgs.systemd}/bin/systemctl --user daemon-reload
    ${pkgs.glib}/bin/gdbus call --session --dest org.freedesktop.DBus \
      --object-path /org/freedesktop/DBus --method org.freedesktop.DBus.ReloadConfig >/dev/null

    # The wrapper execs the selected session in-place, preserving its PID. Watch
    # that lifetime even when SDDM terminates it before the desktop can log out.
    ${pkgs.systemd}/bin/systemctl --user start "site-session-watch@$$.service" || exit 1

    if [ "''${XDG_CURRENT_DESKTOP:-}" = sway ]; then
      unset GTK_IM_MODULE
      export XDG_CURRENT_DESKTOP=sway:X-Sway QT_IM_MODULE=fcitx
    fi

    if [ -n "''${1:-}" ]; then
      eval exec "$@"
    else
      echo "error: missing Wayland session command" >&2
      exit 1
    fi
  '';
in
{
  imports = [
    ./displays.nix
    ./fonts.nix
    ./wallpaper.nix
  ];
  options.site.desktop = {
    enable = lib.mkEnableOption "Sway Wayland workstation";
    sway.enable = lib.mkOption {
      type = lib.types.bool;
      default = true;
    };
  };
  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = config.site.home.enable;
        message = "Enabling site.desktop requires site.home.enable.";
      }
      {
        assertion = cfg.sway.enable;
        message = "Enabling site.desktop requires site.desktop.sway.enable.";
      }
    ];
    services.displayManager.sddm = {
      enable = true;
      wayland.enable = true;
      settings.Theme = {
        CursorTheme = "breeze_cursors";
        CursorSize = 24;
      };
      settings.Wayland.SessionCommand = toString waylandSessionWrapper;
    };
    services.displayManager.defaultSession = "sway";
    programs.sway = {
      enable = cfg.sway.enable;
      package = swayPackage;
      wrapperFeatures.gtk = true;
      extraOptions = [
        "--config"
        (toString userHome.xdg.configFile."sway/config".source)
      ];
      extraSessionCommands = ''
        unset GTK_IM_MODULE
        export XDG_CURRENT_DESKTOP=sway:X-Sway QT_IM_MODULE=fcitx
      '';
    };
    programs.nm-applet.enable = config.networking.networkmanager.enable && cfg.sway.enable;
    systemd.user.services.nm-applet = lib.mkIf config.programs.nm-applet.enable {
      wantedBy = lib.mkForce [ "site-sway.target" ];
      partOf = [ "site-sway.target" ];
    };
    services.dbus.enable = true;
    services.libinput.enable = true;
    services.libinput.touchpad = {
      tapping = true;
      scrollMethod = "twofinger";
      naturalScrolling = false;
      disableWhileTyping = true;
    };
    services.upower.enable = true;
    security.rtkit.enable = true;
    services.pipewire = {
      enable = true;
      pulse.enable = true;
      alsa.enable = true;
      alsa.support32Bit = false;
      jack.enable = false;
      wireplumber.enable = true;
      extraConfig.pipewire."20-desktop-bell"."context.properties"."module.x11.bell" = false;
    };
    security.pam.services.login.kwallet.enable = true;
    security.pam.services.kde.kwallet.enable = true;
    systemd.packages = [
      pkgs.kdePackages.kwallet-pam
      # KDE installs its user unit under share. NixOS imports units from lib.
      (pkgs.linkFarm "kwallet-pam-user-units" {
        "lib/systemd/user" = "${pkgs.kdePackages.kwallet-pam}/share/systemd/user";
      })
    ];
    environment.etc."xdg/kwalletrc".text = ''
      [Wallet]
      Enabled=true
      Default Wallet=kdewallet
      Use One Wallet=true
      [org.freedesktop.secrets]
      apiEnabled=true
    '';
    i18n.inputMethod = {
      enable = true;
      type = "fcitx5";
      fcitx5 = {
        waylandFrontend = true;
        addons = [ pkgs.qt6Packages.fcitx5-chinese-addons ];
        settings = {
          inputMethod = {
            GroupOrder."0" = "Default";
            "Groups/0" = {
              Name = "Default";
              "Default Layout" = "us";
              DefaultIM = "pinyin";
            };
            "Groups/0/Items/0".Name = "keyboard-us";
            "Groups/0/Items/1".Name = "pinyin";
          };
          globalOptions = {
            Behavior = {
              ActiveByDefault = false;
              ShareInputState = "No";
            };
            "Hotkey/TriggerKeys" = {
              "0" = "Super+space";
              "1" = "Shift_L";
            };
            Hotkey = {
              AltTriggerKeys = "";
              EnumerateGroupForwardKeys = "";
              EnumerateGroupBackwardKeys = "";
            };
          };
          addons.classicui.globalSection = {
            Theme = "catppuccin-mocha-mauve";
            DarkTheme = "catppuccin-mocha-mauve";
          };
        };
      };
    };
    xdg.portal = {
      extraPortals = [ pkgs.kdePackages.kwallet ];
      config.sway."org.freedesktop.impl.portal.Secret" = "kwallet";
    };
    environment.etc = {
      "gtk-2.0/gtkrc".text = lib.concatStringsSep "\n" (
        lib.mapAttrsToList (name: value: "${name}=${builtins.toJSON value}") gtkSettings
      );
      "xdg/gtk-3.0/settings.ini".text = lib.generators.toINI { } { Settings = gtkSettings; };
      "xdg/gtk-4.0/settings.ini".text = lib.generators.toINI { } { Settings = gtkSettings; };
    };
    systemd.user.tmpfiles.rules = [
      # Seed a writable file as the session user, who cannot copy store ownership.
      "f %h/.config/gtk-2.0/gtkrc 0600 - - - ${gtk2TmpfilesArgument}"
    ];
    systemd.user.targets.site-sway = {
      bindsTo = [ "graphical-session.target" ];
      wants = [
        "graphical-session-pre.target"
        "xdg-desktop-autostart.target"
      ];
      after = [
        "graphical-session-pre.target"
        "graphical-session.target"
      ];
    };
    systemd.user.services = {
      "site-session-watch@" = {
        description = "Stop graphical services when the login session exits";
        partOf = [ "graphical-session.target" ];
        serviceConfig = {
          Type = "exec";
          ExecStartPre = "${sessionMarker} start login";
          ExecStart = "${pkgs.util-linux}/bin/waitpid --exited %i";
          ExecStopPost = "${sessionMarker} stop login graphical-session.target site-sway.target";
        };
      };
      desktop-health = {
        partOf = [ "graphical-session.target" ];
        after = [ "graphical-session.target" ];
        unitConfig.Requisite = "graphical-session.target";
        enableDefaultPath = false;
        environment.PATH = lib.makeBinPath [
          pkgs.glib
          pkgs.libnotify
          pkgs.systemd
        ];
        serviceConfig = {
          Type = "oneshot";
          TimeoutStopSec = "5s";
          ExecStart =
            "${pkgs.python3}/bin/python3 ${../../scripts/desktop/health.py}"
            + lib.optionalString (config.site.backup.enable or false) " --check-backup";
        };
      };
      sway-session-watch = lib.mkIf cfg.sway.enable {
        wantedBy = [ "site-sway.target" ];
        partOf = [
          "site-sway.target"
          "graphical-session.target"
        ];
        after = [ "graphical-session.target" ];
        unitConfig.ConditionEnvironment = "XDG_CURRENT_DESKTOP=sway:X-Sway";
        serviceConfig = {
          ExecStartPre = "${sessionMarker} start sway";
          ExecStart = "${swayPackage}/bin/swaymsg -m -t subscribe '[\"shutdown\"]'";
          ExecStopPost = "${sessionMarker} stop sway site-sway.target";
        };
      };
      waybar = lib.mkIf cfg.sway.enable (
        swayService "${pkgs.waybar}/bin/waybar -c ${userHome.xdg.configFile."waybar/config".source} -s ${
          userHome.xdg.configFile."waybar/style.css".source
        }"
      );
      mako = lib.mkIf cfg.sway.enable (
        swayService "${pkgs.mako}/bin/mako --config ${userHome.xdg.configFile."mako/config".source}"
      );
      swayidle = lib.mkIf cfg.sway.enable (
        swayService "${pkgs.swayidle}/bin/swayidle -w timeout 60 '${locker}/bin/desktop-lock' lock '${locker}/bin/desktop-lock' before-sleep '${locker}/bin/desktop-lock'"
      );
      sway-polkit = lib.mkIf cfg.sway.enable (
        swayService "${pkgs.kdePackages.polkit-kde-agent-1}/libexec/polkit-kde-authentication-agent-1"
      );
    };
    systemd.user.timers.desktop-health = {
      wantedBy = [ "graphical-session.target" ];
      partOf = [ "graphical-session.target" ];
      timerConfig = {
        OnActiveSec = "30s";
        OnUnitInactiveSec = "1m";
      };
    };
    environment.etc."xdg/kdeglobals".text = ''
      [General]
      font=${builtins.head config.fonts.fontconfig.defaultFonts.sansSerif},10,-1,5,50,0,0,0,0,0
      fixed=${builtins.head config.fonts.fontconfig.defaultFonts.monospace},11,-1,5,50,0,0,0,0,0
    '';
    environment.systemPackages =
      with pkgs;
      [
        pavucontrol
        libnotify
        wl-clipboard
        kdePackages.kwallet-pam
        kdePackages.kwalletmanager
        kdePackages.breeze
        kdePackages.breeze-icons
        adwaita-icon-theme
      ]
      ++ lib.optionals cfg.sway.enable [
        waybar
        mako
      ];
  };
}
