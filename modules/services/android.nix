{
  config,
  lib,
  pkgs,
  userName ? null,
  ...
}:
let
  bwrap = import ../../nix/bwrap.nix { inherit pkgs; };
  socket = "tcp:127.0.0.1:5037";
  adb = "${pkgs.android-tools}/bin/adb";
  clientFiles = [
    "$HOME/Downloads"
    "$HOME/share"
    "$PWD"
    "$TMPDIR"
  ];
  adbClient = bwrap {
    package = pkgs.android-tools;
    name = "adb";
    mode = "scoped";
    network = true;
    extraArgs = [
      "-L"
      socket
    ];
    extraEnvironment.ADB_SERVER_SOCKET = socket;
    passEnvironment = [ "ANDROID_SERIAL" ];
    rwBinds = [ "$HOME/.android" ] ++ clientFiles;
  };
  prepareKey = pkgs.writeShellScript "adb-server-key" ''
    set -eu
    key="$HOME/.android/adbkey"
    if [[ ! -e $key ]]; then
      ${adb} keygen "$key"
    elif [[ ! -s $key.pub ]]; then
      ${adb} pubkey "$key" > "$key.pub"
    fi
    ${pkgs.coreutils}/bin/chmod 0600 "$key"
    ${pkgs.coreutils}/bin/chmod 0644 "$key.pub"
  '';
  waitForServer = pkgs.writeShellScript "adb-server-ready" ''
    # A client connecting before the listener is ready would spawn its own daemon.
    until { : >/dev/tcp/127.0.0.1/5037; } 2>/dev/null; do
      ${pkgs.coreutils}/bin/sleep 0.1
    done
  '';
in
{
  options.site.android.adb.enable = lib.mkEnableOption "USB Android debugging";
  config = lib.mkIf config.site.android.adb.enable {
    # systemd supplies the device uaccess rules.
    users.users.${userName}.extraGroups = [ "kvm" ];
    systemd.user.services.adb-server = {
      description = "Android Debug Bridge USB server";
      serviceConfig = {
        inherit (import ../../lib/service-hardening.nix)
          NoNewPrivileges
          CapabilityBoundingSet
          ProtectSystem
          PrivateTmp
          ProtectKernelTunables
          ProtectKernelModules
          ProtectKernelLogs
          ProtectControlGroups
          RestrictNamespaces
          RestrictRealtime
          RestrictSUIDSGID
          LockPersonality
          SystemCallArchitectures
          SystemCallFilter
          SystemCallErrorNumber
          UMask
          ;
        Type = "exec";
        ExecStartPre = [
          # The writable bind source must exist before systemd masks the home.
          "+${pkgs.coreutils}/bin/install -d -m 0700 %h/.android"
          "${prepareKey}"
        ];
        # adb recognizes the literal "localhost" as a loopback listen address.
        ExecStart = "${adb} -L tcp:localhost:5037 nodaemon server";
        ExecStartPost = "${waitForServer}";
        TimeoutStartSec = "30s";
        TemporaryFileSystem = "%h:ro";
        BindPaths = [
          "%h/.android"
          "-/dev/bus/usb"
        ];
        InaccessiblePaths = [
          "-%t"
          "-/run/docker.sock"
          "-/var/run/docker.sock"
        ]
        ++ lib.optional (config.site.storage.persistRoot != "") "-${config.site.storage.persistRoot}";
        DeviceAllow = [
          "char-usb_device rwm"
          "/dev/bus/usb rwm"
        ];
        RestrictAddressFamilies = [
          "AF_UNIX"
          "AF_INET"
          "AF_INET6"
          "AF_NETLINK"
        ];
        Environment = [
          "HOME=%h"
          "ADB_VENDOR_KEYS=%h/.android"
        ];
      };
    };
    environment.systemPackages = [
      (pkgs.writeShellScriptBin "adb" ''
        set -eu
        args=("$@")
        while (( $# )); do
          case "$1" in
            -s|-t) (( $# >= 2 )) || break; shift 2 ;;
            -d|-e|-s?*|-t?*|--exit-on-write-error) shift ;;
            -a|-H*|-P*|-L*|--one-device|server|nodaemon|fork-server)
              echo "adb: adb-server.service owns the listener at ${socket}" >&2
              exit 2 ;;
            *) break ;;
          esac
        done
        case "''${1:-help}" in
          start-server) exec ${pkgs.systemd}/bin/systemctl --user start adb-server.service ;;
          kill-server) exec ${pkgs.systemd}/bin/systemctl --user stop adb-server.service ;;
          -h) args=(help) ;;
          keygen|pubkey|help|--help|version|--version) ;;
          *) ${pkgs.systemd}/bin/systemctl --user start adb-server.service ;;
        esac
        exec ${adbClient}/bin/adb "''${args[@]}"
      '')
      (bwrap {
        package = pkgs.android-tools;
        name = "fastboot";
        executable = "fastboot";
        mode = "scoped";
        network = false;
        usbDevices = true;
        passEnvironment = [ "ANDROID_SERIAL" ];
        roBinds = clientFiles;
      })
    ];
  };
}
