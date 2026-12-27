{
  config,
  lib,
  pkgs,
  nixosConfig,
  ...
}:
let
  cfg =
    nixosConfig.site.desktop or {
      enable = false;
      sway.enable = false;
    };
  sans = builtins.head nixosConfig.fonts.fontconfig.defaultFonts.sansSerif;
  netEnabled = nixosConfig.site.network.enable or false;
  tailscaleTool = (import ../nix/desktop-tools.nix { inherit pkgs; }).tailscale;
in
{
  config = lib.mkIf (cfg.enable && cfg.sway.enable) {
    programs.waybar = {
      enable = true;
      systemd.enable = false;
      settings.main = {
        layer = "top";
        height = 24;
        spacing = 4;
        # Waybar 0.16.0 can abort in writeSignalToPipe when output removal cancels
        # an IPC worker for sway/workspaces, sway/window, sway/mode or sway/scratchpad.
        # Restore the resize indicator, scratchpad count and tooltip list once
        # upstream makes cancellation safe and repeated hotplug confirms no
        # Waybar restarts, a working idle inhibitor button and both manual and idle locks.
        modules-left = [ "ext/workspaces" ];
        modules-center = [ "wlr/taskbar" ];
        modules-right = [
          "idle_inhibitor"
          "cpu"
          "memory"
          "disk"
          "disk#root"
          "custom/failed"
          "network#ethernet"
          "network#wifi"
        ]
        ++ lib.optional netEnabled "custom/net"
        ++ [
          "custom/tailscale"
          "pulseaudio"
          "backlight"
          "temperature"
          "battery"
          "clock#local"
          "clock#utc"
          "clock#la"
          "clock#cn"
          "tray"
        ];
        "ext/workspaces" = {
          on-click = "activate";
          disable-scroll = true;
        };
        "wlr/taskbar" = {
          active-only = true;
          all-outputs = false;
          format = "{title:.35}";
          truncate = true;
        };
        cpu = {
          format = " {usage}%";
          tooltip = true;
        };
        "custom/failed" = {
          exec = "${pkgs.python3}/bin/python3 ${../scripts/desktop/health.py} --waybar";
          return-type = "json";
          interval = 10;
        };
        memory = {
          format = " {percentage}%";
          tooltip-format = "Memory\nUsed: {used:.1f} GiB / {total:.1f} GiB\nAvailable: {avail:.1f} GiB";
        };
        disk = {
          paths = [ nixosConfig.site.storage.persistRoot ];
          format = " {used}/{total}";
          tooltip-format = "Persistent storage: ${nixosConfig.site.storage.persistRoot}\nUsed: {used} / {total} ({percentage_used}%)\nFree: {free}";
        };
        "disk#root" = {
          paths = [ "/" ];
          format = "/ {used}/{total}";
          tooltip-format = "Root tmpfs: /\nUsed: {used} / {total} ({percentage_used}%)\nFree: {free}";
        };
        "network#ethernet" = {
          interface = "e*";
          family = "ipv4_6";
          interval = 5;
          format-ethernet = "";
          format-linked = " !";
          format-disconnected = "";
          tooltip-format = "Ethernet\nInterface: {ifname}\nIP: {ipaddr}\nGateway: {gwaddr}\n↑ {bandwidthUpBytes}  ↓ {bandwidthDownBytes}";
          tooltip-format-disconnected = "Ethernet disconnected";
        };
        "network#wifi" = {
          interface = "wl*";
          family = "ipv4_6";
          interval = 5;
          format-wifi = " {signalStrength}%";
          format-linked = " !";
          format-disconnected = " ×";
          format-disabled = " off";
          tooltip-format = "Wi-Fi\nInterface: {ifname}\nSSID: {essid}\nIP: {ipaddr}\nGateway: {gwaddr}\nSignal: {signalStrength}% ({signaldBm} dBm)\n↑ {bandwidthUpBytes}  ↓ {bandwidthDownBytes}";
          tooltip-format-disconnected = "Wi-Fi disconnected\nInterface: {ifname}";
          tooltip-format-disabled = "Wi-Fi disabled\nInterface: {ifname}";
        };
        "custom/net" = lib.mkIf netEnabled {
          exec = "/run/current-system/sw/bin/net status --waybar";
          return-type = "json";
          interval = 5;
        };
        "custom/tailscale" = {
          exec = "${tailscaleTool}/bin/desktop-tailscale";
          return-type = "json";
          interval = 10;
        };
        pulseaudio = {
          format = " {volume}%";
          format-muted = "";
          tooltip-format = "Audio: {desc}\nOutput: {volume}%\nMicrophone: {format_source}";
          format-source = "{volume}%";
          format-source-muted = "muted";
          on-click = "${pkgs.pavucontrol}/bin/pavucontrol";
        };
        backlight = {
          format = " {percent}%";
          tooltip-format = "Brightness: {percent}%";
        };
        temperature = {
          format = "{temperatureC}°C";
          tooltip-format = "Temperature: {temperatureC}°C";
        };
        battery = {
          format = "{icon} {capacity}%";
          format-icons = [
            ""
            ""
            ""
            ""
            ""
          ];
          format-charging = " {capacity}%";
          format-full = " {capacity}%";
          format-plugged = " {capacity}%";
          tooltip-format = "Battery: {capacity}%\n{timeTo}\nPower: {power:.1f} W";
          tooltip-format-charging = "Charging: {capacity}%\n{timeTo}\nPower: {power:.1f} W";
          tooltip-format-discharging = "Discharging: {capacity}%\n{timeTo}\nPower: {power:.1f} W";
          tooltip-format-full = "Fully charged: {capacity}%";
          tooltip-format-not-charging = "Connected, not charging: {capacity}%\nPower: {power:.1f} W";
          states = {
            warning = 60;
            critical = 50;
          };
        };
        "clock#local" = {
          format = "{:%m-%d %H:%M %Z}";
          tooltip-format = "{:%A, %Y-%m-%d %H:%M %Z}\n\n<tt>{calendar}</tt>";
          calendar = {
            mode = "month";
            iso8601 = true;
            format.today = "<b><u>{}</u></b>";
          };
        };
        "clock#utc" = {
          timezone = "UTC";
          format = "{:%H:%M UTC}";
          tooltip-format = "UTC\n{:%A, %Y-%m-%d %H:%M %Z}";
        };
        "clock#la" = {
          timezone = "America/Los_Angeles";
          format = "{:%H:%M LA}";
          tooltip-format = "America/Los_Angeles\n{:%A, %Y-%m-%d %H:%M %Z}";
        };
        "clock#cn" = {
          timezone = "Asia/Shanghai";
          format = "{:%H:%M CN}";
          tooltip-format = "Asia/Shanghai\n{:%A, %Y-%m-%d %H:%M %Z}";
        };
        idle_inhibitor = {
          format = "{icon}";
          format-icons = {
            activated = "";
            deactivated = "";
          };
          tooltip-format-activated = "保持活动：点击恢复一分钟自动锁屏";
          tooltip-format-deactivated = "自动锁屏：点击保持活动";
        };
      };
      style = ''
        * { font-family: "${sans}", "Noto Sans CJK SC", "Symbols Nerd Font", sans-serif; font-size: 13px; border: none; min-height: 0; }
        window#waybar { background: #2b303b; color: #ffffff; }
        tooltip { background: #202630; color: #ffffff; border: 1px solid #64727d; border-radius: 4px; }
        tooltip label { padding: 6px 8px; }
        button { border-radius: 0; padding: 0; }
        #workspaces button { color: #ffffff; padding: 0 5px; }
        #workspaces button.active { background: #64727d; box-shadow: inset 0 -2px #ffffff; }
        #workspaces button.urgent { background: #b91c1c; }
        #taskbar { margin: 0 4px; }
        #taskbar button, #taskbar button label { color: #ffffff; background: transparent; }
        #cpu, #memory, #disk, #network, #custom-net, #custom-tailscale, #custom-failed,
        #pulseaudio, #backlight, #temperature, #battery, #clock, #tray,
        #idle_inhibitor { padding: 0 8px; }
        #cpu { background: #2ecc71; color: #101820; }
        #memory { background: #7d3c98; }
        #disk { background: #874000; }
        #network, #custom-tailscale, #tray { background: #21618c; }
        #custom-net { background: #187a45; color: #ffffff; }
        #custom-net.locked { background: #f1c40f; color: #101820; }
        #custom-net.degraded, #custom-net.critical { background: #b91c1c; color: #ffffff; }
        #pulseaudio { background: #f1c40f; color: #101820; }
        #backlight { background: #90b1b1; color: #101820; }
        #temperature { background: #f0932b; color: #101820; }
        #battery { background: #ffffff; color: #101820; }
        #battery.warning { background: #f1c40f; color: #101820; }
        #battery.critical, #network.disconnected, #temperature.critical { background: #b91c1c; color: #ffffff; }
        #battery.charging, #battery.plugged { background: #187a45; color: #ffffff; }
        #clock { background: #45525e; }
        #idle_inhibitor { background: #2d3436; }
        #idle_inhibitor.activated { background: #ecf0f1; color: #202629; }
      '';
    };
  };
}
