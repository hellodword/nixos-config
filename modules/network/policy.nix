{
  config,
  options,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.site.network;
  json = pkgs.formats.json { };
  scripts = ../../scripts/network;
  effective = lib.recursiveUpdate options.site.network.dnsPolicy.default cfg.dnsPolicy;
  tunnelGroups = [
    "cn"
    "global"
  ]
  ++ cfg.purposeGroups;
  policy = json.generate "domain-policy.json" (
    effective
    // {
      inherit (cfg) purposeGroups;
      groups =
        effective.groups
        // lib.genAttrs cfg.purposeGroups (
          name:
          (effective.groups.${name} or effective.groups.global)
          // {
            outbound = name;
          }
        );
      routeFragments = cfg.routeFragments;
      connectionFragments = cfg.connectionFragments;
      jsoncTool = "${pkgs.hujsonfmt}/bin/hujsonfmt";
      regexTool = "${import ../../nix/route-regex.nix { inherit pkgs; }}/bin/route-regex";
      ruleSetTool = "${pkgs.sing-box}/bin/sing-box";
      tailnetUpstream =
        if config.services.tailscale.enable then
          {
            address = "100.100.100.100";
            port = 53;
          }
        else
          null;
      caStore = effective.caStore or "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt";
      inherit tunnelGroups;
      inherit (cfg.dns) ingressIPv4 ingressIPv6;
      clientPort = effective.clientPort or 5302;
      allocPort = effective.allocPort or 5303;
      controlPort = effective.controlPort or 5309;
      controlKeyFile = "${runtimeRoot}/dnsdist-control.key";
    }
  );
  base = json.generate "network-transport.json" (
    lib.recursiveUpdate
      (import ../../lib/network-policy.nix { inherit lib; } {
        inherit (cfg) directNetworks;
        tailscaleInterface = config.services.tailscale.interfaceName;
        tailscale = config.services.tailscale.enable;
        dnsPort = effective.frontPort or 5300;
        bootstrapPort = effective.bootstrapPort or 5301;
        clientPort = effective.clientPort or 5302;
        allocPort = effective.allocPort or 5303;
        fakeIP = effective.fakeIP or true;
      })
      (
        lib.optionalAttrs cfg.clash.enable {
          experimental = {
            clash_api.external_controller = "127.0.0.1:${toString cfg.clash.port}";
          };
        }
      )
  );
  runtimeRoot = "/run/site-network-policy";
  reconcileDirectory = "/run/site-network-ipv6-reconcile";
  reconcilePending = "${reconcileDirectory}/pending";
  requestReconcile = pkgs.writeShellScript "request-ipv6-reconcile" ''
    set -eu
    ${pkgs.coreutils}/bin/mkdir -p -m 0700 ${reconcileDirectory}
    exec ${pkgs.coreutils}/bin/touch ${reconcilePending}
  '';
  consumers = [
    "site-dns.service"
    "sing-box.service"
  ];
  dropBootVeto = pkgs.writeShellScript "drop-site-boot-veto-policy" ''
    set -eu
    exec ${pkgs.python3}/bin/python3 ${scripts}/boot_veto.py --nft ${pkgs.nftables}/bin/nft downgrade-lock
  '';
  runtimeConfig = json.generate "runtime-config.json" {
    inherit policy base;
    root = runtimeRoot;
    group = "site-network-policy";
    prepare_command = prepareCommand;
    dnsdist = "${pkgs.dnsdist}/bin/dnsdist";
    sing_box = lib.getExe pkgs.sing-box;
    provider = cfg.providerFile;
    clash_port = if cfg.clash.enable then cfg.clash.port else null;
    clash_secret = if cfg.clash.enable then cfg.clash.secretFile else null;
    selections = "${
      if cfg.runtimeRouteDirectory != null then
        builtins.dirOf cfg.runtimeRouteDirectory
      else
        "/usr/local/etc/network-policy"
    }/selections.json";
    fragments = cfg.runtimeRouteDirectory;
    connections = cfg.runtimeConnectionDirectory;
    fakeip_exclude = cfg.dns.fakeIP.excludeFile;
    wireguard_key = "/run/site-network/gateway.key";
    wireguard_peer = "/run/site-network/client.pub";
    tailscale = config.services.tailscale.enable;
    tailscale_interface = config.services.tailscale.interfaceName;
    front_port = effective.frontPort or 5300;
  };
  prepareCommand = pkgs.writeShellScript "prepare-network-policy" ''
    set -eu
    private="$1"
    shift
    exec ${pkgs.systemd}/bin/systemd-run --quiet --wait --pipe --collect \
      --service-type=exec --property=DynamicUser=yes \
      --property=RootDirectory=${runtimeRoot}/sandbox \
      --property=MountAPIVFS=yes \
      --property=BindReadOnlyPaths=${
        lib.escapeShellArg (
          lib.concatMapStringsSep " " builtins.toJSON (
            [
              "/nix/store"
              "/etc/passwd"
              "/etc/group"
            ]
            ++ cfg.policyReadOnlyPaths
          )
        )
      } \
      --property="BindReadOnlyPaths=$private/inputs:/inputs" \
      ${
        lib.optionalString (cfg.runtimeRouteDirectory != null)
          ''--property="BindReadOnlyPaths=$private/inputs/route.d:"${lib.escapeShellArg (builtins.toJSON cfg.runtimeRouteDirectory)}''
      } \
      ${
        lib.optionalString (cfg.runtimeConnectionDirectory != null)
          ''--property="BindReadOnlyPaths=$private/inputs/connection.d:"${lib.escapeShellArg (builtins.toJSON cfg.runtimeConnectionDirectory)}''
      } \
      --property="BindPaths=$private/output:/output" \
      --property=ProtectSystem=strict --property=ProtectHome=yes \
      --property=PrivateTmp=yes --property=PrivateDevices=yes --property=PrivateNetwork=yes \
      --property=NoNewPrivileges=yes --property=CapabilityBoundingSet= \
      --property=RestrictNamespaces=yes --property=RestrictSUIDSGID=yes \
      --property=ProtectKernelTunables=yes --property=ProtectKernelModules=yes \
      --property=ProtectControlGroups=yes --property=LockPersonality=yes \
      --property=SystemCallArchitectures=native --property=TimeoutStartSec=5min \
      --setenv=PATH=${lib.makeBinPath [ pkgs.hujsonfmt ]} \
      ${pkgs.python3}/bin/python3 ${scripts}/runtime_policy.py prepare --stage /output "$@"
  '';
  runtimeCommand = pkgs.writeShellScript "network-policy-command" ''
    set -eu
    export LC_ALL=C
    export PATH=${
      lib.makeBinPath (
        [
          pkgs.systemd
          pkgs.iproute2
          pkgs.nftables
          pkgs.networkmanager
          config.services.mullvad-vpn.package
        ]
        ++ lib.optional config.services.tailscale.enable config.services.tailscale.package
      )
    }:$PATH
    export MULLVAD_RPC_SOCKET_PATH=/run/site-network-control/mullvad.sock
    if [ "$EUID" -ne 0 ]; then echo 'Network policy operations require root' >&2; exit 1; fi
    ${pkgs.coreutils}/bin/install -d -m 0755 -g site-network-policy ${runtimeRoot}
    ${pkgs.coreutils}/bin/install -d -m 0755 ${runtimeRoot}/sandbox
    exec ${pkgs.python3}/bin/python3 ${scripts}/runtime_policy.py "$@" --config ${runtimeConfig}
  '';

  dnsClient = pkgs.writeText "dnsdist-client.conf" ''
    local keyFile = assert(io.open('${runtimeRoot}/dnsdist-control.key', 'r'))
    setKey(assert(keyFile:read('*l')))
    keyFile:close()
    controlSocket('127.0.0.1:${toString (effective.controlPort or 5309)}')
  '';
  netConfig = json.generate "net-config.json" {
    inherit runtimeConfig dnsClient;
    inherit (cfg) runtimeCommand;
    excludePolicy = cfg.exclude.policy;
    excludeScript = "${scripts}/exclude.py";
    journalctl = "${pkgs.systemd}/bin/journalctl";
    systemctl = "${pkgs.systemd}/bin/systemctl";
    resolvectl = "${pkgs.systemd}/bin/resolvectl";
    tail = "${pkgs.coreutils}/bin/tail";
    regexTool = "${import ../../nix/route-regex.nix { inherit pkgs; }}/bin/route-regex";
  };
  net = pkgs.runCommand "net" { nativeBuildInputs = [ pkgs.shellcheck ]; } ''
    mkdir -p "$out/bin" "$out/lib" "$out/share/bash-completion/completions"
    ${pkgs.python3}/bin/python3 -IS -c \
      'import py_compile, sys; py_compile.compile(sys.argv[1], sys.argv[2], doraise=True)' \
      ${scripts}/net_cli.py "$out/lib/net_cli.pyc"
    cat > "$out/bin/net" <<'PY'
    #!${pkgs.python3}/bin/python3 -IS
    import sys
    sys.path[:0] = ["@lib@", "${scripts}", "${pkgs.python3Packages.dnspython}/${pkgs.python3.sitePackages}"]
    import net_cli
    sys.exit(net_cli.main(sys.argv[1:], "${netConfig}", __file__))
    PY
    substituteInPlace "$out/bin/net" --replace-fail '@lib@' "$out/lib"
    chmod +x "$out/bin/net"
    shellcheck --shell=bash ${scripts}/net-completion.bash
    cp ${scripts}/net-completion.bash "$out/share/bash-completion/completions/net"
  '';

in
{
  options.site.network = {
    runtimeCommand = lib.mkOption {
      type = lib.types.path;
      internal = true;
      readOnly = true;
    };
    enable = lib.mkEnableOption "integrated transparent DNS, proxy and Lockdown stack";
    purposeGroups = lib.mkOption {
      type = lib.types.listOf (lib.types.strMatching "[a-z][a-z0-9-]*");
      default = [ ];
      description = "Additional provider purposes sharing domain routing and resolver selection.";
    };
    ipv6.enable = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Default dual-stack selection when ipv6.mode is unspecified.";
    };
    ipv6.mode = lib.mkOption {
      type = lib.types.enum [
        "on"
        "underlay"
        "off"
      ];
      default = if cfg.ipv6.enable then "on" else "off";
      description = "Boot-time IPv6 mode. Underlay enables physical IPv6 for Tailscale transport.";
    };
    dnsPolicy = lib.mkOption {
      type = json.type;
      description = "DNS listeners, encrypted upstream groups and ECS settings.";
      default = {
        groups = {
          cn.upstreams = (builtins.fromTOML (builtins.readFile ../../data/network/dns-upstreams.toml)).direct;
          global.upstreams =
            (builtins.fromTOML (builtins.readFile ../../data/network/dns-upstreams.toml)).proxy;
        };
      };
    };
    routeFragments = lib.mkOption {
      type = lib.types.attrsOf json.type;
      default = { };
      description = "Filename-keyed sing-box route fragments, applied in bytewise filename order.";
    };
    connectionFragments = lib.mkOption {
      type = lib.types.attrsOf json.type;
      default = { };
      description = "Native sing-box route fragments, ordered together with shared domain fragments by filename.";
    };
    runtimeConnectionDirectory = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Persistent connection.d fragments for sing-box; same-name local files replace declared fragments.";
    };
    policyReadOnlyPaths = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "Additional absolute paths available read-only to the sandboxed policy validator and sing-box.service, such as local rule sets or TLS CA files.";
    };
    runtimeRouteDirectory = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Directory of persistent route fragments; local files replace declarative files with the same name.";
    };
    activePolicy = lib.mkOption {
      type = lib.types.str;
      internal = true;
      readOnly = true;
    };
  };
  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.ipv6.mode != "underlay" || config.services.tailscale.enable;
        message = "site.network.ipv6.mode = underlay requires services.tailscale.enable.";
      }
      {
        assertion =
          cfg.purposeGroups == [ ]
          || (lib.all (
            name:
            !(lib.elem name [
              "cn"
              "global"
              "direct"
              "private"
              "reject"
              "fakeip"
              "tailnet"
              "local"
              "auto"
              "proxy"
              "transparent"
            ])
          ) cfg.purposeGroups);
        message = "Purpose groups require distinct names outside the built-in routes.";
      }
      {
        assertion =
          cfg.runtimeRouteDirectory == null || !lib.hasPrefix "/nix/store/" cfg.runtimeRouteDirectory;
        message = "Runtime route fragments must use a writable directory outside the Nix store.";
      }
    ];
    site.network.routeFragments = {
      "00-defaults.json" = lib.mkDefault { final = "proxy"; };
      "10-tailnet.json" = lib.mkDefault {
        rules = [
          {
            domain_suffix = [
              "ts.net"
              "0.e.1.a.c.5.1.1.a.7.d.f.ip6.arpa"
            ]
            ++ map (n: "${toString n}.100.in-addr.arpa") (lib.range 64 127);
            action = "route";
            outbound = if config.services.tailscale.enable then "tailnet" else "private";
          }
        ];
      };
      "15-tailscale-services.json" = lib.mkDefault {
        rules = [
          {
            domain_suffix = [
              "tailscale.com"
              "tailscale.io"
            ];
            action = "route";
            outbound = "direct";
          }
        ];
      };
      "20-private.json" = lib.mkDefault {
        rules = [
          {
            domain_suffix = [
              "lan"
              "local"
              "localhost"
              "home.arpa"
              "invalid"
              "test"
              "onion"
              "10.in-addr.arpa"
              "127.in-addr.arpa"
              "0.in-addr.arpa"
              "168.192.in-addr.arpa"
              "254.169.in-addr.arpa"
              "d.f.ip6.arpa"
              "c.f.ip6.arpa"
              "8.e.f.ip6.arpa"
              "9.e.f.ip6.arpa"
              "a.e.f.ip6.arpa"
              "b.e.f.ip6.arpa"
            ]
            ++ map (n: "${toString n}.172.in-addr.arpa") (lib.range 16 31);
            action = "route";
            outbound = "private";
          }
        ];
      };
      "90-cn.json" = lib.mkIf (!cfg.purposeRouting.enable) (
        lib.mkDefault {
          rules = [
            {
              domain_suffix = [ "cn" ];
              action = "route";
              outbound = "direct";
            }
          ];
        }
      );
    };
    site.network.runtimeCommand = runtimeCommand;
    environment.etc."site-network/purposes.txt".text = lib.concatMapStrings (name: name + "\n") (
      [ "proxy" ] ++ cfg.purposeGroups
    );
    site.network.activePolicy = "${runtimeRoot}/current";
    environment.etc."site-network/ipv6.json".source = json.generate "network-ipv6.json" {
      inherit (cfg.ipv6) mode;
      clashPort = if cfg.clash.enable then cfg.clash.port else null;
      enable = cfg.ipv6.mode == "on";
      dnsIngress = cfg.dns.ingressIPv6;
      dnsPort = effective.frontPort or 5300;
      tailscale = config.services.tailscale.enable;
      tailscaleInterface = config.services.tailscale.interfaceName;
      inherit (cfg) tailscalePorts;
    };
    users.groups.site-network-policy = { };
    networking.nftables.enable = true;
    networking.nftables.flushRuleset = false;
    systemd.services.site-dns.serviceConfig = {
      ExecStartPost = [
        "+${pkgs.systemd}/bin/systemctl --no-block start site-network-veto-reconcile.service"
      ];
      ExecStopPost = [ "+${dropBootVeto}" ];
    };
    systemd.services.site-network-veto-reconcile = {
      description = "Converge early-boot network veto after protected services start";
      after = [ "site-network-policy.service" ];
      requires = [ "site-network-policy.service" ];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${runtimeCommand} reconcile-veto";
        UMask = "0027";
      };
    };
    systemd.services.site-network-policy = {
      description = "Validate and publish the initial network policy";
      before = consumers;
      requires = [
        "site-network-address-family.service"
        "site-network-prepare.service"
      ];
      wants = [ "mullvad-daemon.service" ];
      after = [
        "site-network-address-family.service"
        "site-network-prepare.service"
        "mullvad-daemon.service"
      ];
      unitConfig.RequiresMountsFor =
        lib.optional (cfg.runtimeRouteDirectory != null) cfg.runtimeRouteDirectory
        ++ lib.optional (cfg.runtimeConnectionDirectory != null) cfg.runtimeConnectionDirectory
        ++ [ (builtins.dirOf cfg.providerFile) ];
      path = [ pkgs.systemd ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${runtimeCommand} bootstrap";
        RuntimeDirectory = "site-network-policy";
        RuntimeDirectoryMode = "0755";
        RuntimeDirectoryPreserve = "yes";
        Group = "site-network-policy";
        UMask = "0027";
      };
    };
    environment.systemPackages = [ net ];
    systemd.services.site-network-status = {
      description = "Refresh the public network status snapshot";
      after = [ "site-network-policy.service" ];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${runtimeCommand} refresh-status";
      };
    };
    systemd.timers.site-network-status = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "15s";
        OnUnitActiveSec = "15s";
        AccuracySec = "5s";
      };
    };
    systemd.services.site-network-address-family = {
      description = "Initialize the host network address family";
      wantedBy = [ "network-pre.target" ];
      wants = [ "network-pre.target" ];
      requires = [ "nftables.service" ];
      after = [ "nftables.service" ];
      before = [
        "network-pre.target"
        "site-network-routing.service"
        "shutdown.target"
      ];
      conflicts = [ "shutdown.target" ];
      unitConfig.DefaultDependencies = false;
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${runtimeCommand} initialize";
      };
    };
    systemd.tmpfiles.rules = [ "d ${reconcileDirectory} 0700 root root -" ];
    systemd.paths.site-network-ipv6-reconcile = {
      description = "Watch for interfaces needing address family configuration";
      wantedBy = [ "paths.target" ];
      pathConfig.PathExists = reconcilePending;
    };
    systemd.services.site-network-ipv6-reconcile = {
      description = "Apply the current address family to connected interfaces";
      requires = [ "site-network-address-family.service" ];
      after = [ "site-network-address-family.service" ];
      serviceConfig = {
        Type = "oneshot";
        # Collect a burst before scanning. Events during the scan create the next request;
        # restore the marker if reconciliation fails so path/service recovery retries cleanly.
        ExecStartPre = [
          "${pkgs.coreutils}/bin/sleep 3"
          "${pkgs.coreutils}/bin/rm -f ${reconcilePending}"
        ];
        ExecStart = "${runtimeCommand} reconcile";
        ExecStopPost = pkgs.writeShellScript "restore-ipv6-reconcile-on-failure" ''
          if [ "''${SERVICE_RESULT:-success}" != "success" ]; then
            exec ${requestReconcile}
          fi
        '';
        Restart = "on-failure";
        RestartSec = "2s";
      };
    };
    networking.networkmanager.dispatcherScripts = lib.mkIf config.networking.networkmanager.enable [
      {
        source = pkgs.writeShellScript "network-address-family" ''
          case "$2" in
            up|dhcp6-change|connectivity-change)
              exec ${requestReconcile}
              ;;
          esac
        '';
      }
    ];
    services.udev.extraRules = ''
      ACTION=="add", SUBSYSTEM=="net", ENV{INTERFACE}!="veth*", RUN+="${requestReconcile}"
    '';
    networking.getaddrinfo.precedence = {
      "::1/128" = 50;
      "::/0" = 40;
      "2002::/16" = 30;
      "::/96" = 20;
      "::ffff:0:0/96" = 100;
    };
  };
}
