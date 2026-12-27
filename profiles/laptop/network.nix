{ config, lib, ... }:
{
  site.network = {
    ipv6.mode = lib.mkDefault (if config.services.tailscale.enable then "underlay" else "off");
    clash.enable = lib.mkDefault true;
    localAccess.enable = lib.mkDefault true;
    enable = lib.mkDefault true;
    purposeRouting.enable = lib.mkDefault true;
  };
}
