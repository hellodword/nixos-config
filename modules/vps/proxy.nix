{
  config,
  lib,
  pkgs,
  node,
  vps,
  ...
}:
let
  name = config.networking.hostName;
  peers = lib.filterAttrs (peer: _: peer != name) vps.nodes;
  release = "/var/lib/site-vps/releases/${node.release}";
  certDirectory = "site-vps-certificate/${node.certificateId}";
  certState = "/var/lib/${certDirectory}";
  certificate = "${certState}/current";
  interface = node.interface or "eth0";
  web = node.web or { };
  hardened = import ../../lib/service-hardening.nix;
  reload = pkgs.writeShellScript "reload-vps-certificate" ''
    set -eu
    ${pkgs.coreutils}/bin/mkdir -p -m 0700 ${certState}
    exec 9>>${certState}/.lock
    ${pkgs.util-linux}/bin/flock 9
    while true; do
      generation=$(readlink ${certificate} || true)
      action=start
      if [ -f ${certState}/changed ]; then action=restart; fi
      ${pkgs.util-linux}/bin/flock -u 9
      for unit in site-vps-proxy.service ${lib.optionalString (web != { }) "nginx.service"}; do
        if [ "$action" = start ]; then
          state=$(${pkgs.systemd}/bin/systemctl show -P ActiveState "$unit")
          [ "$state" = failed ] || [ "$state" = inactive ] || continue
          [ -f ${certificate}/tls.crt ] && [ -f ${certificate}/tls.key ] || continue
        fi
        ${pkgs.systemd}/bin/systemctl reset-failed "$unit" || true
        ${pkgs.systemd}/bin/systemctl "$action" "$unit"
      done
      ${pkgs.util-linux}/bin/flock 9
      [ "$(readlink ${certificate} || true)" = "$generation" ] || continue
      if [ "$action" = start ] && [ -f ${certState}/changed ]; then continue; fi
      rm -f ${certState}/changed ${certState}/pending
      break
    done
  '';
in
{
  boot.kernel.sysctl."net.ipv4.ip_forward" = 1;
  networking.firewall = {
    allowedTCPPorts = [ 443 ];
    allowedUDPPorts = [ node.udpPort ];
    filterForward = true;
    extraForwardRules = lib.concatStringsSep "\n" (
      lib.mapAttrsToList (_: peer: ''
        iifname "${interface}" ip daddr ${peer.address} udp dport ${toString peer.udpPort} ct status dnat accept
      '') peers
    );
  };
  networking.nftables.tables.site_vps = {
    family = "ip";
    content = ''
      chain prerouting {
        type nat hook prerouting priority dstnat; policy accept;
        ${lib.concatStringsSep "\n" (
          lib.mapAttrsToList (_: peer: ''
            iifname "${interface}" fib daddr type local udp dport ${toString peer.udpPort} dnat to ${peer.address}:${toString peer.udpPort}
          '') peers
        )}
      }
      chain postrouting {
        type nat hook postrouting priority srcnat; policy accept;
        ${lib.concatStringsSep "\n" (
          lib.mapAttrsToList (_: peer: ''
            oifname "${interface}" ip daddr ${peer.address} udp dport ${toString peer.udpPort} ct status dnat masquerade
          '') peers
        )}
      }
    '';
  };
  services.haproxy = {
    enable = true;
    config = ''
      global
        maxconn 2048
      defaults
        mode tcp
        timeout connect 5s
        timeout client 5m
        timeout server 5m
      frontend tls
        bind 0.0.0.0:443
        ${lib.optionalString config.networking.enableIPv6 "bind [::]:443 v6only"}
        tcp-request inspect-delay 5s
        tcp-request content accept if { req.ssl_hello_type 1 }
        ${lib.concatStringsSep "\n" (
          lib.mapAttrsToList (peerName: peer: ''
            use_backend proxy-${peerName} if { req.ssl_sni -i ${peer.serverName} }
          '') vps.nodes
        )}
        ${lib.optionalString (
          web != { }
        ) "use_backend web if { req.ssl_sni -i ${lib.concatStringsSep " " (builtins.attrNames web)} }"}
      ${lib.concatStringsSep "\n" (
        lib.mapAttrsToList (peerName: peer: ''
          backend proxy-${peerName}
            server owner ${if peerName == name then "127.0.0.1:14443" else "${peer.address}:443"}
        '') vps.nodes
      )}
      ${lib.optionalString (web != { }) ''
        backend web
          server nginx 127.0.0.1:18443 send-proxy-v2
      ''}
    '';
  };
  users.groups.site-vps-certificate = { };
  users.users.site-vps-certificate = {
    isSystemUser = true;
    group = "site-vps-certificate";
  };
  systemd.services.site-vps-certificate = {
    description = "Fetch the VPS TLS certificate";
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    onSuccess = [ "site-vps-certificate-reload.service" ];
    path = [ pkgs.openssl ];
    environment.SSL_CERT_FILE = config.security.pki.caBundle;
    serviceConfig = hardened // {
      Type = "oneshot";
      DynamicUser = false;
      User = "site-vps-certificate";
      Group = "site-vps-certificate";
      StateDirectory = [
        "site-vps-certificate"
        certDirectory
      ];
      StateDirectoryMode = "0700";
      LoadCredential = [ "request:${release}/certificate.json" ];
      ExecStart = "${pkgs.python3}/bin/python3 ${../../scripts/vps/certificate.py} --request %d/request --state ${certState} --ca-file ${config.security.pki.caBundle}";
      TimeoutStartSec = "2min";
    };
  };
  systemd.services.site-vps-certificate-reload = {
    description = "Reload VPS services after TLS certificate update";
    after = [ "site-vps-certificate.service" ];
    onSuccess = [ "site-vps-certificate-gc.service" ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = reload;
    };
  };
  systemd.timers.site-vps-certificate = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "daily";
      RandomizedDelaySec = "1h";
      Persistent = true;
      OnBootSec = "2min";
    };
  };
  systemd.services.site-vps-proxy = {
    description = "Authenticated VPS proxy exits";
    wantedBy = [ "multi-user.target" ];
    wants = [
      "site-vps-certificate.service"
      "network-online.target"
    ];
    after = [
      "site-vps-certificate.service"
      "network-online.target"
    ];
    restartTriggers = [ release ];
    serviceConfig = hardened // {
      LoadCredential = [
        "proxy.json:${release}/proxy.json"
        "tls.crt:${certificate}/tls.crt"
        "tls.key:${certificate}/tls.key"
      ];
      ExecStartPre = "${pkgs.sing-box}/bin/sing-box check -c %d/proxy.json";
      ExecStart = "${pkgs.sing-box}/bin/sing-box run -c %d/proxy.json";
      Restart = "on-failure";
      RestartSec = "30s";
      LimitNOFILE = 65536;
      RestrictAddressFamilies = hardened.RestrictAddressFamilies ++ [ "AF_NETLINK" ];
    };
  };
  services.nginx = lib.mkIf (web != { }) {
    enable = true;
    virtualHosts = lib.mapAttrs (_: upstream: {
      onlySSL = true;
      listen = [
        {
          addr = "127.0.0.1";
          port = 18443;
          ssl = true;
          proxyProtocol = true;
        }
      ];
      sslCertificate = "/run/credentials/nginx.service/tls.crt";
      sslCertificateKey = "/run/credentials/nginx.service/tls.key";
      locations."/".proxyPass = upstream;
      extraConfig = "set_real_ip_from 127.0.0.1; real_ip_header proxy_protocol;";
    }) web;
  };
  systemd.services.nginx = lib.mkIf (web != { }) {
    after = [ "site-vps-certificate.service" ];
    wants = [ "site-vps-certificate.service" ];
    serviceConfig.LoadCredential = [
      "tls.crt:${certificate}/tls.crt"
      "tls.key:${certificate}/tls.key"
    ];
  };
  systemd.services.site-vps-gc = {
    description = "Prune unreferenced VPS release credentials";
    wantedBy = [ "multi-user.target" ];
    wants = [ "site-vps-certificate-gc.service" ];
    after = [ "site-vps-proxy.service" ];
    serviceConfig = hardened // {
      Type = "oneshot";
      DynamicUser = false;
      User = "root";
      Group = "root";
      ReadWritePaths = [ "-/var/lib/site-vps/releases" ];
      ExecStart = "${pkgs.python3}/bin/python3 ${../../scripts/vps/gc_state.py} --no-certificates --keep-release ${lib.escapeShellArg node.release}";
    };
  };
  systemd.services.site-vps-certificate-gc = {
    description = "Prune unreferenced VPS TLS certificate bundles";
    wantedBy = [ "multi-user.target" ];
    after = [
      "site-vps-proxy.service"
      "site-vps-certificate.service"
      "site-vps-certificate-reload.service"
    ]
    ++ lib.optional (web != { }) "nginx.service";
    serviceConfig = hardened // {
      Type = "oneshot";
      DynamicUser = false;
      User = "site-vps-certificate";
      Group = "site-vps-certificate";
      StateDirectory = "site-vps-certificate";
      StateDirectoryMode = "0700";
      ExecStart = "${pkgs.python3}/bin/python3 ${../../scripts/vps/gc_state.py} --no-releases --keep-certificate ${lib.escapeShellArg node.certificateId}";
    };
  };
  systemd.timers.site-vps-gc = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "daily";
      RandomizedDelaySec = "1h";
      Persistent = true;
    };
  };
}
