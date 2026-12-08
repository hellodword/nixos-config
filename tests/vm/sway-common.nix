{ scenario }:
{ pkgs, ... }:
{
  imports = [
    (import ./background.nix { inherit scenario; })
    ../fixtures/vm-sops.nix
    ../../profiles/laptop/persistence.nix
    ../../modules/core/home.nix
    ../../modules/core/cli.nix
    ../../modules/desktop/workstation.nix
    ../../modules/desktop/fonts.nix
  ];
  _module.args.userName = "desktop";
  time.timeZone = "America/New_York";
  boot.kernelPackages = pkgs.linuxPackages_6_18;
  virtualisation = {
    cores = 2;
    diskSize = 2048;
    fileSystems."/persist" = {
      device = "/dev/vdb";
      fsType = "ext4";
      autoFormat = true;
      neededForBoot = true;
    };
  };
  home-manager.users.desktop.home.stateVersion = "22.11";
  users.users.desktop = {
    isNormalUser = true;
    uid = 1000;
    password = "synthetic-fixture-only";
  };
  site = {
    desktop.enable = true;
    cli.enable = true;
  };
  hardware.graphics.enable = true;
  services.displayManager.sddm.settings.Users.MaximumUid = 1000;
  environment.variables = {
    WLR_BACKENDS = "drm,libinput,headless";
    WLR_HEADLESS_OUTPUTS = "0";
    WLR_RENDERER = "pixman";
    LIBGL_ALWAYS_SOFTWARE = "1";
  };
  environment.systemPackages = [
    pkgs.jq
    pkgs.procps
  ];
}
