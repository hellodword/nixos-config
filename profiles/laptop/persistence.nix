{
  config,
  lib,
  userName,
  ...
}:
let
  kdeFiles = [
    ".config/kwalletrc"
    ".config/kdeglobals"
  ];
in
{
  # State remains accessible when a capability is disabled. Keep the accounts
  # owning persistent daemon directories for the lifetime of those paths.
  users.users.chrony = {
    uid = config.ids.uids.chrony;
    group = "chrony";
  };
  users.groups.chrony.gid = config.ids.gids.chrony;
  users.users.ncps = {
    isSystemUser = true;
    group = "ncps";
  };
  users.groups.ncps = { };
  users.users.sing-box = {
    isSystemUser = true;
    group = "sing-box";
  };
  users.groups.sing-box = { };
  users.users.usbmux = {
    isSystemUser = true;
    inherit (config.services.usbmuxd) group;
  };
  users.groups.usbmux = { };
  users.users.${userName}.homeMode = "0700";
  systemd.tmpfiles.rules = map (
    file:
    "f ${config.site.storage.persistRoot}${
      config.users.users.${userName}.home
    }/${file} 0600 ${userName} ${config.users.users.${userName}.group} -"
  ) kdeFiles;
  environment.persistence.${config.site.storage.persistRoot} = {
    hideMounts = true;
    files = [
      "/etc/machine-id"
    ]
    ++ lib.concatMap (key: [
      key.path
      "${key.path}.pub"
    ]) config.services.openssh.hostKeys;
    directories = [
      "/var/lib/systemd"
      "/var/lib/nixos"
      "/var/lib/site-files"
      {
        directory = "/var/lib/chrony";
        user = "chrony";
        group = "chrony";
        mode = "0750";
      }
      {
        directory = "/var/cache/nix";
        mode = "1777";
      }
      "/var/cache/fwupd"
      {
        directory = "/root/.cache/nix";
        mode = "0700";
      }
      {
        directory = "/var/log/journal";
        group = "systemd-journal";
        mode = "2755";
      }
      {
        directory = "/etc/nixos";
        user = userName;
        group = "root";
        mode = "0755";
      }
      {
        directory = "/var/lib/sops-nix";
        mode = "0700";
      }
      "/var/lib/sddm"
      "/var/lib/docker"
      {
        directory = "/var/lib/ncps";
        user = "ncps";
        group = "ncps";
        mode = "0700";
      }
      {
        directory = "/var/lib/lockdown";
        inherit (config.services.usbmuxd) user group;
        mode = "2775";
      }
      {
        directory = "/etc/NetworkManager/system-connections";
        mode = "0700";
      }
      {
        directory = "/var/lib/NetworkManager";
        mode = "0700";
      }
      "/usr/local/etc/sing-box"
      "/usr/local/etc/network-policy"
      {
        directory = "/var/lib/site-network";
        mode = "0700";
      }
      {
        directory = "/var/lib/tailscale";
        mode = "0700";
      }
      "/var/log/mullvad-vpn"
      "/var/lib/logrotate"
      {
        directory = "/var/lib/sing-box";
        user = "sing-box";
        group = "sing-box";
        mode = "0700";
      }
      # Persistent state directory required by external agents-misc vm-test-nix-executor.
      "/var/lib/vm-test-nix-executor"
    ]
    ++ lib.concatLists (
      lib.mapAttrsToList (name: _: [
        {
          directory = "/var/lib/site-backup-${name}";
          mode = "0700";
        }
        {
          directory = "/var/cache/restic-backups-${config.networking.hostName}-${name}";
          mode = "0700";
        }
      ]) (config.site.backup.targets or { })
    );
    users.${userName} = {
      directories = [
        "dev/park"
        "dev/workspace"
        "dev/playground"
        "dev/note"
        "backups"
        "share"
        "go"
        ".docker"
        ".codex"
        ".gemini"
        ".paseo"
        ".config/opencode"
        ".local/share/opencode"
        ".agents-viewer"
        ".cache/nix"
        "Desktop"
        "Documents"
        "Downloads"
        "Music"
        "Pictures"
        "Videos"
        ".local/state"
        ".local/share/nix"
        ".local/share/zoxide"
        ".config/nife"
        {
          directory = ".gnupg";
          mode = "0700";
        }
        {
          directory = ".ssh";
          mode = "0700";
        }
        {
          directory = ".pki";
          mode = "0700";
        }
        {
          directory = ".config/site-files";
          mode = "0700";
        }
        ".config/git"
        ".config/mozilla/firefox"
        ".cache/mozilla/firefox"
        ".config/google-chrome"
        ".config/google-chrome-direct"
        ".cache/google-chrome-direct"
        ".config/Bitwarden"
        ".config/Bitwarden CLI"
        ".config/kdeconnect"
        ".config/Code"
        ".vscode"
        ".vscode-shared"
        ".cache/vscode-cpptools"
        ".config/gtk-2.0"
        ".config/gtk-3.0"
        ".config/gtk-4.0"
        ".config/fcitx5"
        ".local/share/fcitx5"
        ".local/share/kwalletd"
        ".config/kanshi"
        ".config/VirtualBox"
        "VirtualBox VMs"
        ".android"
        ".config/anytype"
        ".config/libreoffice"
        ".config/remmina"
        ".local/share/remmina"
        ".config/freerdp"
        ".config/safeeyes"
      ];
      files = [
        ".bash_history"
        ".cache/rofi3.druncache"
      ]
      ++ map (file: {
        inherit file;
        # KConfig resolves the link before replacing a file atomically.
        method = "symlink";
      }) kdeFiles;
    };
  };
}
