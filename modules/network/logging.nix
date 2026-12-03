{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.site.network;
  journalUnits = [
    "sing-box"
    "site-dns"
    "site-dns-events"
    "site-dns-race-cn"
    "site-dns-race-global"
  ]
  ++ map (name: "site-dns-race-${name}") cfg.purposeGroups;
  journalConfig = pkgs.writeText "journald-network.conf" ''
    [Journal]
    Storage=persistent
    SystemMaxUse=4G
    SystemMaxFileSize=64M
    MaxRetentionSec=7day
    Compress=yes
    RateLimitIntervalSec=0
    LineMax=512K
  '';
  rotation = pkgs.writeText "mullvad-logrotate.conf" ''
    /var/log/mullvad-vpn/*.log {
      daily
      maxsize 16M
      rotate 4
      maxage 7
      compress
      copytruncate
      missingok
      notifempty
      su root root
    }
  '';
in
{
  config = lib.mkIf (cfg.enable or false) {
    environment.etc."systemd/journald@network.conf".source = journalConfig;
    systemd.services =
      lib.genAttrs journalUnits (_: {
        # Keep the journal stream open until each service finishes shutting down.
        after = [ "systemd-journald@network.service" ];
        serviceConfig.LogNamespace = "network";
      })
      // {
        "systemd-journald@network" = {
          overrideStrategy = "asDropin";
          # The namespace opens its persistent files at startup. Wait for the
          # impermanence bind mount rather than writing into an ephemeral root.
          unitConfig.RequiresMountsFor = [ "/var/log/journal" ];
          restartTriggers = [ journalConfig ];
          stopIfChanged = false;
        };
        site-network-logrotate = {
          description = "Rotate Mullvad diagnostic logs";
          serviceConfig = {
            Type = "oneshot";
            StateDirectory = "logrotate";
            ExecStart = "${pkgs.logrotate}/bin/logrotate --state /var/lib/logrotate/site-network.status ${rotation}";
          };
        };
      };
    systemd.timers.site-network-logrotate = {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnCalendar = "*:0/5";
        AccuracySec = "30s";
        Persistent = true;
      };
    };
  };
}
