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
      ./unit/__init__.py
      ./unit/test_desktop_session.py
      ./unit/test_httpserver.py
      ./unit/test_upgrade.py
      ./unit/test_vscode_cdp.py
      ../infra/testing/runtime.py
      ../infra/testing/vscode_cdp.py
      ../modules/services/files.nix
      ../scripts/containers/cache_layout.py
      ../scripts/containers/port_forward.py
      ../scripts/containers/prune_caches.py
      ../scripts/desktop/health.py
      ../scripts/desktop/power.py
      ../scripts/desktop/wallpaper.py
      ../scripts/devtools/bwrap-dbus-launch.c
      ../scripts/devtools/bwrap-exec.c
      ../scripts/devtools/bwrap-secret-env.c
      ../scripts/devtools/bwrap-xwayland-init.c
      ../scripts/devtools/sandbox.py
      ../scripts/devtools/wayland-secctx-launch.c
      ../scripts/files/httpserver.py
    ];
  };
  dbusSessionConf = pkgs.runCommandLocal "desktop-test-dbus-session.conf" { } ''
    sed '/\/etc\/dbus-1/d' ${pkgs.dbus}/share/dbus-1/session.conf > "$out"
  '';
in
import ./upgrade.nix
  {
    inherit pkgs;
    job = "desktop";
    warnings = {
      fonts = "Fontconfig did not select Simplified Chinese glyphs";
      layout = "Pango mixed-script glyph coverage or width differs";
      schedule = "Wallpaper timer scheduling differs";
      fetch = "Wallpaper download or refresh state differs";
      interrupted = "Interrupted wallpaper download did not recover cleanly";
      display = "Sway wallpaper selection or presentation differs";
      rotation = "Wallpaper rotation did not cycle through the library";
    };
  }
  (
    mode:
    pkgs.runCommand "desktop-configuration-and-fonts"
      {
        nativeBuildInputs = with pkgs; [
          (python3.withPackages (p: [
            p.pillow
            p.playwright
          ]))
          fontconfig
          openssl
          pango.bin
          stdenv.cc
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
        ${mode.setup}
        mkdir -p $out
        python3 -m unittest -v \
          tests.unit.test_vscode_cdp \
          tests.unit.test_upgrade \
          tests.unit.test_desktop_session \
          tests.unit.test_httpserver
        dbus-run-session --config-file ${dbusSessionConf} -- \
          python3 -m tests.integration.desktop --sway-config ${
            home.xdg.configFile."sway/config".source
          } --output $out
        ${mode.finish [ "desktop" ]}
      ''
  )
