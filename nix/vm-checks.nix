{
  inputs,
  pkgs,
  system,
  upgradeWarnings ? rec {
    backup = {
      stop = "Stopping an interrupted backup took at least 30 seconds";
      shutdown = "Shutdown during backup exceeded 60 seconds";
      delivery = "Backup notification text differs";
      notification_quota = "Notification container resource or log limits differ";
    };
    network-local = {
      inherit (backup) notification_quota;
      notification_recovery = "Bark delivery did not recover after a network or Docker transition";
      status = "Network command diagnostics or status details differ";
      restart = "Policy activation restarted an unchanged DNS service";
      trace = "DNS rule traces, dnstap records or proxy debug output are incomplete";
      mullvad_log = "Mullvad log queries, rotation or compression failed";
    };
    network-overlay = {
      inherit (network-local) status;
      trace = "The Exit Node DNS trace does not identify the direct rule";
      udp = "Tailscale netcheck did not establish UDP connectivity";
      direct = "Tailscale reached the peer only through DERP";
      direct4 = "Tailscale used DERP instead of direct public IPv4";
      direct6 = "Tailscale used DERP instead of direct IPv6";
    };
    files = {
      mime = "Temporary share media type or range response differs";
      editing = "Share access code entry or editing differs";
      navigation = "Device profile navigation or download differs";
      nss = "The browser could not import or select the device identity through NSS";
      diagnostics = "HTTPS request diagnostics or body truncation differ";
    };
    boot-persist = {
      cursor = "Breeze cursor resources are missing";
      fonts = "Default GTK or KDE fonts differ";
    };
    sway = {
      inherit (boot-persist) cursor;
      adb = "ADB client service control or device listing differs";
      pager = "bat paging in the desktop session differs";
      portal = "Desktop portal settings are unavailable";
      associations = "Default PDF or HTML application differs";
      health = "The desktop health timer is inactive";
      rotation = "Wallpaper selection or rotation differs";
      wallpaper = "The selected wallpaper is not displayed";
      displays = "Kanshi output layout or hotplug recovery differs";
      workspaces = "Workspace movement or switching differs";
      waybar = "Waybar is inactive or restarted";
      highlight = "Waybar workspace highlighting or button placement differs";
      indicator = "Waybar idle inhibitor appearance differs";
      launcher = "Rofi command paste or launch failed";
      logout = "Logout reached confirmation with Firefox still running";
      theme = "The Fcitx candidate theme could not be selected";
      screenshot = "An input screenshot could not be saved";
    };
  },
}:
let
  mkChecks =
    vmPkgs:
    map (
      scenario:
      let
        job = "vm-${scenario}";
        test = inputs.infra.lib.testing.mkTest vmPkgs (
          import (../tests/vm + "/${scenario}.nix") { inherit inputs; }
        );
        warnings = upgradeWarnings.${scenario} or { };
      in
      {
        name = job;
        value =
          if warnings == { } then
            test
          else
            import ../tests/upgrade.nix
              {
                pkgs = vmPkgs;
                inherit job warnings;
              }
              (
                mode:
                test.extend {
                  modules = [
                    {
                      testScript = vmPkgs.lib.mkBefore ''
                        from runpy import run_path
                        checks = run_path("${mode.module}")["checks"]
                      '';
                    }
                  ]
                  ++ vmPkgs.lib.optional mode.upgrade {
                    testScript = vmPkgs.lib.mkAfter "checks.write(driver.out_dir)";
                  };
                }
              );
      }
    );
in
{
  laptop = mkChecks pkgs [
    "network-local"
    "network-overlay"
    "boot-persist"
    "sway"
    "backup"
    "files"
  ];
  remote = mkChecks inputs.nixpkgs-remote.legacyPackages.${system} [ "vps" ];
}
