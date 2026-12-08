{ scenario }:
{
  config,
  lib,
  pkgs,
  ...
}:
let
  backup = config.site.backup.enable or false;
  network = config.site.network.enable or false;
  desktop = config.site.desktop.enable or false;
  wallpaper = desktop && config.site.desktop.sway.enable;
  deferred =
    names:
    lib.genAttrs names (_: {
      wantedBy = lib.mkForce [ ];
    });
in
{
  environment.sessionVariables = lib.mkIf desktop {
    QT_LOGGING_RULES = "qt.quick.focus=true";
  };
  services.displayManager.sddm.settings.General.GreeterEnvironment =
    lib.mkIf desktop "QT_LOGGING_RULES=qt.quick.focus=true";
  # The VPS scenario supplies the authenticated time source.
  systemd.services = deferred (
    lib.optional (scenario != "vps" && config.services.chrony.enable) "chronyd"
  );

  # Scheduled operations start after their scenario has prepared its data and
  # peers. Notification retries and status refreshes keep their normal schedule.
  systemd.timers =
    deferred (
      lib.optionals (scenario == "backup" && backup) (
        map (name: "site-backup-${name}-automatic") (
          builtins.attrNames (lib.filterAttrs (_: target: target.automatic.enable) config.site.backup.targets)
        )
      )
      ++ lib.optional (scenario == "network" && network) "site-network-logrotate"
      ++ lib.optional (
        scenario == "vps" && config.systemd.services ? site-vps-certificate
      ) "site-vps-certificate"
      ++ lib.optional (scenario == "vps" && config.systemd.services ? site-vps-gc) "site-vps-gc"
      ++ lib.optional (config.nix.gc.automatic or false) "nix-gc"
      ++ lib.optional (config.virtualisation.docker.autoPrune.enable or false) "docker-prune"
      ++ lib.optional (
        config.systemd.services ? site-devcontainer-cache-prune
      ) "site-devcontainer-cache-prune"
    )
    //
      lib.optionalAttrs (scenario == "backup" && backup && (config.site.notifications.enable or false))
        (
          lib.mapAttrs' (
            name: _:
            lib.nameValuePair "site-backup-${name}-notify" {
              timerConfig = {
                OnBootSec = lib.mkForce "10s";
                OnUnitActiveSec = lib.mkForce "15s";
                AccuracySec = lib.mkForce "1s";
              };
            }
          ) config.site.backup.targets
        );

  # Local wallpapers and deterministic timer triggers keep the Sway and boot
  # persistence scenarios independent of external wallpaper fetch schedules.
  systemd.user.timers = deferred (
    lib.optional (scenario == "boot-persist" && desktop) "desktop-health"
    ++ lib.optional (
      builtins.elem scenario [
        "boot-persist"
        "sway"
      ]
      && wallpaper
    ) "site-wallpaper"
  );
  systemd.user.services.site-wallpaper-schedule =
    lib.mkIf
      (
        builtins.elem scenario [
          "boot-persist"
          "sway"
        ]
        && wallpaper
      )
      {
        serviceConfig.ExecStart = lib.mkForce "${pkgs.coreutils}/bin/true";
      };
}
