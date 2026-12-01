{
  config,
  userName,
  lib,
  ...
}:
let
  home = lib.removePrefix "/" config.users.users.${userName}.home;
  optional = path: { inherit path; };
  electronCache = [
    "Cache"
    "Code Cache"
    "GPUCache"
    "DawnCache"
    "DawnGraphiteCache"
    "DawnWebGPUCache"
    "Crashpad"
    "Shared Dictionary"
  ];
in
{
  site.backup = {
    enable = lib.mkDefault true;
    source = lib.mkDefault config.site.storage.persistRoot;
    roots = [
      {
        path = "etc/machine-id";
        required = true;
      }
      {
        path = "etc/ssh";
        required = true;
        includePaths = [
          "ssh_host_*_key"
          "ssh_host_*_key.pub"
        ];
      }
      {
        path = "var/lib/sops-nix";
        required = true;
      }
      {
        path = "etc/secureboot";
        required = config.boot.lanzaboote.enable or false;
      }
      {
        path = "var/lib/site-network";
        excludeNames = [ "mullvad-cache" ];
      }
      {
        path = "${home}/.gnupg";
        required = true;
        excludeNames = [
          "gpg-agent.conf"
          "gpg.conf"
          "scdaemon.conf"
          "random_seed"
        ];
        excludePaths = [ "*.lock" ];
      }
      {
        path = "${home}/.ssh";
        required = true;
        excludeNames = [ "config" ];
      }
      (optional "${home}/.config/Bitwarden/data.json")
      (optional "${home}/.config/Bitwarden CLI/data.json")
      {
        path = "${home}/.config/anytype";
        excludeNames = electronCache ++ [ "logs" ];
      }
    ]
    ++
      map
        (profile: {
          path = "${home}/.config/mozilla/firefox/${profile}";
          includePaths = [
            "cookies.sqlite"
            "cookies.sqlite-wal"
            "logins.json"
            "cert9.db"
            "cert9.db-wal"
            "key4.db"
            "key4.db-wal"
            "pkcs11.txt"
            "ClientAuthRememberList.bin"
            "ClientAuthRememberList.txt"
            "containers.json"
            "sessionstore.jsonlz4"
            "sessionstore-backups/*"
            "webappsstore.sqlite"
            "webappsstore.sqlite-wal"
            "storage.sqlite"
            "storage.sqlite-wal"
            "storage/default/*/.metadata-v2"
            "storage/default/*/ls/*"
            "storage/default/*/idb/*"
            "storage/permanent/https*/*.metadata-v2"
            "storage/permanent/https*/ls/*"
            "storage/permanent/https*/idb/*"
          ];
        })
        [
          "default"
          "origin"
        ]
    ++ map optional [
      "${home}/backups/git"
      "${home}/backups/webdav"
      "${home}/.pki/nssdb"
      "${home}/.config/site-files"
      "${home}/.config/kdeconnect"
      "${home}/.local/share/kwalletd"
      "${home}/.config/kwalletrc"
      "${home}/.config/gtk-2.0/gtkrc"
      "${home}/.config/gtk-3.0/settings.ini"
      "${home}/.config/gtk-4.0/settings.ini"
      "${home}/.config/kdeglobals"
      "${home}/.config/kwinrc"
      "${home}/.config/kcminputrc"
      "${home}/.config/plasmashellrc"
      "${home}/.config/plasma-org.kde.plasma.desktop-appletsrc"
      "${home}/.config/plasma-workspace"
      "${home}/.local/share/kscreen"
      "${home}/.config/kwinoutputconfig.json"
      "${home}/.config/kanshi"
      "${home}/.config/fcitx5"
      "${home}/.local/share/fcitx5"
      "${home}/.config/git/local.inc"
      "etc/NetworkManager/system-connections"
      "var/lib/NetworkManager/secret_key"
      "var/lib/tailscale/tailscaled.state"
      "var/lib/site-files"
      "usr/local/etc/sing-box"
      "usr/local/etc/network-policy"
      "${home}/.android/adbkey"
      "${home}/.android/adbkey.pub"
    ];
  };

}
