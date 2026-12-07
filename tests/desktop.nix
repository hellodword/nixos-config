{
  pkgs,
  config,
  userName,
}:
let
  home = config.home-manager.users.${userName};
  source = pkgs.lib.fileset.toSource {
    root = ../.;
    fileset = pkgs.lib.fileset.unions [
      ./__init__.py
      ./support.py
      ./integration/__init__.py
      ./integration/desktop.py
      ../scripts/desktop/wallpaper.py
    ];
  };
  dbusSessionConf = pkgs.runCommandLocal "desktop-test-dbus-session.conf" { } ''
    sed '/\/etc\/dbus-1/d' ${pkgs.dbus}/share/dbus-1/session.conf > "$out"
  '';
in
pkgs.runCommand "desktop-configuration-and-fonts"
  {
    nativeBuildInputs = with pkgs; [
      (python3.withPackages (p: [ p.pillow ]))
      fontconfig
      openssl
      pango.bin
      dbus
      (import ../nix/sway.nix { inherit pkgs; })
    ];
    FONTCONFIG_FILE = pkgs.makeFontsConf {
      fontDirectories = config.fonts.packages;
      impureFontDirectories = [ ];
      includes = map (p: "${p}/etc/fonts/conf.d") config.fonts.fontconfig.confPackages;
    };
    WLR_BACKENDS = "headless";
    WLR_RENDERER = "pixman";
  }
  ''
    cp -r ${source}/. .
    mkdir -p $out
    dbus-run-session --config-file ${dbusSessionConf} -- \
      python3 -m tests.integration.desktop --sway-config ${
        home.xdg.configFile."sway/config".source
      } --output $out
  ''
