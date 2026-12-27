# oranc serves OCI requests on host loopback :37515. On the Docker bridge,
# harmonia exports the host store read-only on :37516 and ncps proxies upstream
# caches and accepts signed container uploads on :37517.
{
  config,
  lib,
  pkgs,
  userName ? null,
  ...
}:
let
  cfg = config.site.containers;
  caches = import ../../nix/cache-config.nix;
  hardening = import ../../lib/service-hardening.nix;
  hasUser = userName != null && userName != "";
  userHome = if hasUser then config.users.users.${userName}.home else "";
  userGroup = if hasUser then config.users.users.${userName}.group else "";
  stateRoot = "${userHome}/.local/state/devcontainers";
  cacheRoot = "${stateRoot}/cache";
  persistRoot = config.site.storage.persistRoot;
  orancEnabled = config.site.cache.enable or false;
  bridgeCachePorts =
    lib.optional cfg.hostStoreCache.enable cfg.hostStoreCache.port
    ++ lib.optional cfg.sharedCache.enable cfg.sharedCache.port;
  bridgeCachePortSet = "{ ${lib.concatMapStringsSep ", " toString bridgeCachePorts} }";
  pruneBin = pkgs.writeShellApplication {
    name = "devcontainer-cache-prune";
    runtimeInputs = [
      config.virtualisation.docker.package
      pkgs.python3
    ];
    text = ''
      exec python3 -sE ${../../scripts/containers}/prune_caches.py "$@"
    '';
  };
  prunePkg = pkgs.runCommand "devcontainer-cache-prune" { } ''
    ${pruneBin}/bin/devcontainer-cache-prune --help >/dev/null
    mkdir -p "$out/bin"
    ln -s ${pruneBin}/bin/devcontainer-cache-prune "$out/bin/devcontainer-cache-prune"
  '';
in
{
  imports = [
    ../core/reserved-ports.nix
    ../network/containers.nix
  ];
  options.site.containers = {
    enable = lib.mkEnableOption "container-focused host development";
    hostStoreCache = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Export the host /nix/store read-only over HTTP to local Docker bridges via Harmonia.";
      };
      listenAddress = lib.mkOption {
        type = lib.types.str;
        default = caches.hostStore.listenAddress;
        description = "Container bridge IPv4 address bound by Harmonia.";
      };
      port = lib.mkOption {
        type = lib.types.port;
        default = caches.hostStore.port;
        description = "TCP port bound by Harmonia on the container bridge.";
      };
      priority = lib.mkOption {
        type = lib.types.ints.positive;
        default = caches.hostStore.priority;
        description = "Binary cache priority advertised in /nix-cache-info.";
      };
    };
    sharedCache = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Serve upstream caches and signed container uploads via ncps on local Docker bridges.";
      };
      listenAddress = lib.mkOption {
        type = lib.types.str;
        default = caches.sharedCache.listenAddress;
        description = "Container bridge IPv4 address bound by ncps.";
      };
      port = lib.mkOption {
        type = lib.types.port;
        default = caches.sharedCache.port;
        description = "TCP port bound by ncps on the container bridge.";
      };
      priority = lib.mkOption {
        type = lib.types.ints.positive;
        default = caches.sharedCache.priority;
        description = "Substituter priority for containers using ncps.";
      };
      publicKey = lib.mkOption {
        type = lib.types.str;
        default = caches.sharedCache.publicKey;
        description = "Nix public key accepted by ncps for signed container uploads.";
      };
      uploadKeyFile = lib.mkOption {
        type = lib.types.str;
        default =
          if persistRoot != "" then
            "${persistRoot}/etc/nix/devcontainer-cache.sec"
          else
            caches.sharedCache.uploadKeyFile;
        defaultText = lib.literalMD "`<persistRoot>/etc/nix/devcontainer-cache.sec` or `${caches.sharedCache.uploadKeyFile}` when the persistence root is empty";
        description = "Runtime path to the signing key used by container upload clients.";
      };
      maxSize = lib.mkOption {
        type = lib.types.str;
        default = "30G";
        description = "Maximum size of the local ncps cache.";
      };
      lruSchedule = lib.mkOption {
        type = lib.types.str;
        default = "15 * * * *";
        description = "Cron schedule for evicting least recently used cache entries.";
      };
      netrcFile = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = if orancEnabled then config.site.cache.netrcFile else null;
        defaultText = lib.literalExpression "if config.site.cache.enable then config.site.cache.netrcFile else null";
        description = "Runtime netrc file loaded as a systemd credential for upstream requests.";
      };
      upstream = {
        urls = lib.mkOption {
          type = lib.types.listOf lib.types.str;
          default = caches.sharedCache.upstream.urls;
          description = "Binary cache URLs queried by ncps.";
        };
        publicKeys = lib.mkOption {
          type = lib.types.listOf lib.types.str;
          default = caches.sharedCache.upstream.publicKeys;
          description = "Nix public keys used by ncps to verify upstream signatures.";
        };
      };
    };
    sharedCachePrune = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = hasUser;
        defaultText = lib.literalExpression "userName != null && userName != \"\"";
        description = "Schedule container-isolated reclamation for shared devcontainer caches.";
      };
      image = lib.mkOption {
        type = lib.types.str;
        default = "ghcr.io/hellodword/devcontainers-dev:latest";
        description = "Container image providing devcontainer-runtime prune-caches.";
      };
      dates = lib.mkOption {
        type = lib.types.singleLineStr;
        default = "daily";
        description = "systemd calendar schedule for shared devcontainer cache reclamation.";
      };
      randomizedDelaySec = lib.mkOption {
        type = lib.types.singleLineStr;
        default = "30m";
        description = "Randomized delay added before scheduled cache reclamation.";
      };
    };
  };
  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      {
        virtualisation.docker = {
          enable = true;
          autoPrune = {
            enable = true;
            dates = "weekly";
            flags = [ "--filter=label!=org.nixos-config.service" ];
          };
          daemon.settings = {
            bip = lib.mkDefault "${caches.bridgeAddress}/16";
            live-restore = true;
            log-driver = "local";
            runtimes.runsc = {
              path = "${pkgs.gvisor}/bin/runsc";
              runtimeArgs = [ "--platform=systrap" ];
            };
          };
        };
        users.users = lib.mkIf hasUser {
          ${userName} = {
            extraGroups = [ "docker" ];
            subUidRanges = [
              {
                startUid = 100000;
                count = 65536;
              }
            ];
            subGidRanges = [
              {
                startGid = 100000;
                count = 65536;
              }
            ];
          };
        };
        environment.systemPackages = [ pkgs.docker-compose ] ++ lib.optional hasUser prunePkg;
        systemd.tmpfiles.rules = lib.optionals hasUser [
          "d ${userHome}/.local 0700 ${userName} ${userGroup} -"
          "d ${userHome}/.local/state 0700 ${userName} ${userGroup} -"
          "d ${stateRoot} 0700 ${userName} ${userGroup} -"
          "d ${cacheRoot} 0700 ${userName} ${userGroup} -"
        ];
      }
      (lib.mkIf cfg.hostStoreCache.enable {
        assertions = [
          {
            assertion = config.nix.settings.require-sigs;
            message = "Host store cache export requires Nix signature verification.";
          }
        ];
        services.harmonia.cache = {
          enable = true;
          settings = {
            bind = "${cfg.hostStoreCache.listenAddress}:${toString cfg.hostStoreCache.port}";
            priority = cfg.hostStoreCache.priority;
            workers = 8;
          };
        };
        systemd.sockets.harmonia.socketConfig.FreeBind = true;
        systemd.services.harmonia = {
          wantedBy = [ "docker.service" ];
          serviceConfig = {
            inherit (hardening)
              RemoveIPC
              RestrictSUIDSGID
              SystemCallErrorNumber
              ;
            UMask = lib.mkForce hardening.UMask;
            TimeoutStopSec = "10s";
          };
        };
      })
      (lib.mkIf cfg.sharedCache.enable {
        assertions = [
          {
            assertion = config.nix.settings.require-sigs;
            message = "The shared container cache requires Nix signature verification.";
          }
          {
            assertion = builtins.match "[^ :]+:[A-Za-z0-9+/]{43}=" cfg.sharedCache.publicKey != null;
            message = "The shared container cache requires a 32-byte signing public key for uploads.";
          }
          {
            assertion =
              cfg.sharedCache.netrcFile == null
              || (
                lib.hasPrefix "/" cfg.sharedCache.netrcFile
                && !lib.hasPrefix "/nix/store/" cfg.sharedCache.netrcFile
              );
            message = "The ncps netrc must be an absolute runtime path outside the Nix store.";
          }
          {
            assertion =
              !cfg.hostStoreCache.enable
              || !(lib.any (
                url: lib.hasInfix "${cfg.hostStoreCache.listenAddress}:${toString cfg.hostStoreCache.port}" url
              ) cfg.sharedCache.upstream.urls);
            message = "Harmonia must never be an ncps upstream.";
          }
        ];
        services.ncps = {
          enable = true;
          server.addr = "${cfg.sharedCache.listenAddress}:${toString cfg.sharedCache.port}";
          analytics.reporting.enable = false;
          netrcFile =
            if cfg.sharedCache.netrcFile != null then "/run/credentials/ncps.service/netrc" else null;
          cache = {
            hostName = config.networking.hostName;
            inherit (cfg.sharedCache) maxSize upstream;
            lru.schedule = cfg.sharedCache.lruSchedule;
            signNarinfo = false;
            allowPutVerb = true;
            requireTrustedSignature = true;
            trustedUploadKeys = [ cfg.sharedCache.publicKey ];
          };
        };
        systemd.services.ncps = {
          requires = [ "docker.service" ];
          wants = lib.optional orancEnabled "oranc.service";
          after = [
            "docker.service"
            "systemd-tmpfiles-setup.service"
          ]
          ++ lib.optional orancEnabled "oranc.service";
          wantedBy = [ "docker.service" ];
          serviceConfig = {
            TimeoutStopSec = "10s";
          }
          // lib.optionalAttrs (cfg.sharedCache.netrcFile != null) {
            LoadCredential = [ "netrc:${cfg.sharedCache.netrcFile}" ];
          };
        };
      })
      (lib.mkIf (bridgeCachePorts != [ ]) {
        site.reservedPorts = bridgeCachePorts;
        networking.firewall.extraInputRules = ''
          iifname "docker0" tcp dport ${bridgeCachePortSet} accept
          iifname "br-*" tcp dport ${bridgeCachePortSet} accept
        '';
        networking.nftables.tables.site-container-caches = {
          family = "inet";
          content = ''
            chain input {
              type filter hook input priority -20; policy accept;
              iifname != "lo" iifname != "docker0" iifname != "br-*" tcp dport ${bridgeCachePortSet} drop
            }
          '';
        };
      })
      (lib.mkIf (cfg.sharedCachePrune.enable && hasUser) {
        systemd.services.site-devcontainer-cache-prune = {
          description = "Prune shared devcontainer caches inside an isolated container";
          requires = [ "docker.service" ];
          after = [
            "docker.service"
            "local-fs.target"
            "systemd-tmpfiles-setup.service"
          ];
          serviceConfig = {
            Type = "oneshot";
            User = userName;
            Group = userGroup;
            SupplementaryGroups = [ "docker" ];
            ExecStart =
              "${prunePkg}/bin/devcontainer-cache-prune"
              + " --cache-root ${lib.escapeShellArg cacheRoot}"
              + lib.optionalString (persistRoot != "") " --persist-root ${lib.escapeShellArg persistRoot}"
              + " --image ${lib.escapeShellArg cfg.sharedCachePrune.image}";
            Nice = 15;
            IOSchedulingClass = "idle";
            CPUWeight = 10;
            IOWeight = 10;
            TimeoutStartSec = "30m";
            TimeoutStopSec = "30s";
            NoNewPrivileges = true;
            CapabilityBoundingSet = "";
            ProtectSystem = "strict";
            TemporaryFileSystem = "${userHome}:ro";
            BindPaths = [ cacheRoot ];
            InaccessiblePaths = lib.optional (persistRoot != "") "-${persistRoot}";
            PrivateTmp = true;
            PrivateDevices = true;
            ProtectKernelTunables = true;
            ProtectKernelModules = true;
            ProtectKernelLogs = true;
            ProtectControlGroups = true;
            ProtectClock = true;
            ProtectHostname = true;
            RestrictNamespaces = true;
            RestrictRealtime = true;
            RestrictSUIDSGID = true;
            LockPersonality = true;
            MemoryDenyWriteExecute = true;
            SystemCallArchitectures = "native";
            SystemCallFilter = [ "@system-service" ];
            SystemCallErrorNumber = "EPERM";
            RestrictAddressFamilies = [ "AF_UNIX" ];
            UMask = "0077";
          };
        };
        systemd.timers.site-devcontainer-cache-prune = {
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnCalendar = cfg.sharedCachePrune.dates;
            Persistent = true;
            RandomizedDelaySec = cfg.sharedCachePrune.randomizedDelaySec;
          };
        };
      })
    ]
  );
}
