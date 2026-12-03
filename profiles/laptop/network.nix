{ lib, ... }:
{
  site.network = {
    ipv6.enable = lib.mkDefault false;
    localAccess.enable = lib.mkDefault true;
    enable = lib.mkDefault true;
    purposeRouting.enable = lib.mkDefault true;
  };
}
