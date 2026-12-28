{
  pkgs,
  inputs,
  laptop,
  userName,
  vmChecks,
}:
let
  allVmChecks = vmChecks.laptop ++ vmChecks.remote;
  pythonCheck =
    name: paths: tools: command:
    let
      source = pkgs.lib.fileset.toSource {
        root = ../.;
        fileset =
          pkgs.lib.fileset.intersection
            (pkgs.lib.fileset.fileFilter (
              file: file.hasExt "py" || file.hasExt "toml" || file.hasExt "json" || file.hasExt "bash"
            ) ../.)
            (
              pkgs.lib.fileset.unions (
                [
                  ../tests/__init__.py
                  ../tests/support.py
                  ../tests/integration/__init__.py
                  ../tests/unit/__init__.py
                ]
                ++ paths
              )
            );
      };
    in
    pkgs.runCommand name { nativeBuildInputs = tools; } ''
      cp -r ${source}/. .
      ${command}
      touch $out
    '';
  mixedPythonCheck =
    {
      job,
      warnings,
      steps,
    }:
    name: paths: tools: command:
    import ../tests/upgrade.nix { inherit pkgs job warnings; } (
      mode:
      pythonCheck name paths tools ''
        ${mode.setup}
        ${command}
        ${mode.finish steps}
      ''
    );
  policy = pkgs.writeText "network-test-policy.json" (
    builtins.toJSON (import ../tests/fixtures/network-policy.nix { inherit (pkgs) lib; })
  );
  purposePolicy =
    let
      client = laptop.extendModules {
        modules = [ { services.tailscale.enable = pkgs.lib.mkForce false; } ];
      };
    in
    pkgs.writeText "client-purpose-policy.json" (
      builtins.toJSON {
        inherit (client.config.site.network) purposeGroups routeFragments connectionFragments;
      }
    );
  python = pkgs.python3.withPackages (p: [
    p.apprise
    p.pyyaml
    p.dnspython
    p.h2
  ]);
in
rec {
  lint = import ./lint.nix { inherit pkgs; };
  sandbox =
    let
      inherit (pkgs) lib;
      words = lib.splitString " ";
      home = laptop.config.home-manager.users.${userName};
      fixture = pkgs.runCommand "sandbox-probe-1" { } ''
        mkdir -p "$out"/{bin,libexec,share/applications,etc/xdg/autostart,share/dbus-1/services}
        for path in bin/sandbox-probe bin/optional bin/wrangler libexec/kdeconnectd; do
          ln -s ${pkgs.bash}/bin/bash "$out/$path"
        done
        cat > "$out/share/applications/probe.desktop" <<EOF
        [Desktop Entry]
        Exec="$out/bin/sandbox-probe" --open %U
        TryExec=optional
        [Desktop Action External]
        Exec=/other/bin/sandbox-probe %F
        EOF
        cat > "$out/etc/xdg/autostart/probe.desktop" <<EOF
        [Desktop Entry]
        Exec=kdeconnectd --autostart
        TryExec=$out/libexec/kdeconnectd
        EOF
        cat > "$out/share/dbus-1/services/probe.service" <<EOF
        [D-BUS Service]
        Name=org.example.Probe
        Exec="$out/libexec/kdeconnectd" --dbus
        EOF
      '';
      recorder = pkgs.writeShellScriptBin "bwrap" ''
        printf '%s\0' "$PPID" "$@"
        while (( $# )); do
          if [[ $1 == -- ]]; then break; fi
          if [[ $1 == --ro-bind-data ]]; then
            IFS= read -r line <&"$2"
            printf '%s\0' "$line"
          fi
          shift
        done
      '';
      recordedPkgs = pkgs // {
        bubblewrap = recorder;
      };
      bwrapLib = import ./bwrap.nix { inherit pkgs; };
      recordedBwrapLib = import ./bwrap.nix { pkgs = recordedPkgs; };
      rejects =
        mode: cases:
        builtins.all (
          bad:
          !(builtins.tryEval (
            (bwrapLib (
              {
                package = fixture;
                inherit mode;
              }
              // bad
            )).drvPath
          )).success
        ) cases;
      roFullRejects = rejects "ro-full" [
        { gpuDevices = true; }
        { waylandSocket = true; }
        { xwayland = true; }
        { dbus = { }; }
        { disableUserns = false; }
        { roFileArgsUnder = [ "$HOME/.gemini" ]; }
      ];
      invalidConfigRejects = rejects "scoped" [
        { dbus.unknownKey = true; }
        {
          passEnvironment = [ "BW_SESSION" ];
          secretEnvironment = [ "BW_SESSION" ];
        }
        {
          extraEnvironment.BW_SESSION = "leak";
          secretEnvironment = [ "BW_SESSION" ];
        }
        { appId = ""; }
        {
          mode = "hermetic";
          roFileArgsUnder = [ "$HOME/.gemini" ];
        }
        { roFileArgsUnder = [ "/" ]; }
        { unknownAttr = true; }
      ];
      firejailEnableRejected =
        let
          eval = import ../home/sandbox.nix {
            config = home;
            inherit lib pkgs;
            nixosConfig = laptop.config // {
              programs = (laptop.config.programs or { }) // {
                firejail.enable = true;
              };
            };
          };
        in
        !(builtins.all (a: a.assertion) eval.config.content.assertions);
      sandboxDbusSessionConf = pkgs.runCommandLocal "sandbox-test-dbus-session.conf" { } ''
        sed '/\/etc\/dbus-1/d' ${pkgs.dbus}/share/dbus-1/session.conf > "$out"
      '';
      devTools = import ./dev-tools.nix {
        inherit inputs;
        pkgs = recordedPkgs;
        system = pkgs.stdenv.hostPlatform.system;
      };
      realDevToolsSet = import ./dev-tools.nix {
        inherit inputs pkgs;
        system = pkgs.stdenv.hostPlatform.system;
      };
      cliPackages = (import ../home/cli-packages.nix { pkgs = recordedPkgs; }).home.packages;
      cliPackage =
        name: lib.findFirst (pkg: pkg.name == name) (throw "missing CLI package ${name}") cliPackages;
      hostAdb = lib.findFirst (
        pkg: (pkg.name or "") == "adb"
      ) (throw "missing host adb wrapper") laptop.config.environment.systemPackages;
      storeFile = pkgs.writeText "sandbox-store-input" "fixture data\n";
      modes = {
        hermetic = { };
        ro-full = { };
        ro-host.network = true;
        rw-work = { };
        scoped = {
          roBinds = [
            "$HOME/input"
            "$HOME/.ssh/config"
            "$HOME/.gnupg"
            "$HOME/absent"
            "$PWD"
            "$PWD/.secrets/granted"
          ];
          rwBinds = [
            "$HOME/state with spaces"
            "$TMPDIR"
          ];
          audioSocket = true;
          usbDevices = true;
          passEnvironment = words "SSH_AUTH_SOCK TERMINFO_DIRS";
          extraEnvironment.FIXED_VALUE = "declared $value";
        };
        scoped-ro-cwd = {
          mode = "scoped";
          roBinds = words "$PWD $TMPDIR";
        };
        scoped-rw-cwd = {
          mode = "scoped";
          rwBinds = words "$PWD $TMPDIR";
        };
        scoped-nested-grants = {
          mode = "scoped";
          rwBinds = [ "$HOME" ];
          roBinds = words "$HOME/.codex/checkout $PWD/.secrets/granted";
        };
        host-pid = {
          mode = "hermetic";
          name = "pid-probe";
          executable = "sandbox-probe";
          unsharePid = false;
        };
        host-pid-network = {
          mode = "hermetic";
          unsharePid = false;
          dieWithParent = false;
          network = true;
          passEnvironment = words "BW_SESSION TERMINFO_DIRS";
          extraEnvironment.TERMINFO_DIRS = "/tmp/terminfo";
        };
      };
      wrappers =
        packages:
        lib.mapAttrs (
          key: opts:
          let
            wrapper = import ./bwrap.nix { pkgs = packages; } (
              {
                package = fixture;
                runtime = [ pkgs.hello ];
                storePaths = [ storeFile ];
                extraArgs = words "--noprofile --norc";
                mode = key;
              }
              // opts
            );
          in
          "${wrapper}/bin/${opts.name or "sandbox-probe"}"
        ) modes;
      toolFixture =
        opts:
        import ./tool-sandbox.nix { pkgs = recordedPkgs; } (
          {
            package = fixture;
            passEnvironment = [ "TERMINFO_DIRS" ];
          }
          // opts
        );
      mkAppFixture =
        pname: bins: execLine:
        pkgs.runCommand "${pname}-fixture-1"
          {
            inherit pname;
            version = "1";
          }
          ''
            mkdir -p "$out"/{bin,share/applications}
            for b in ${lib.escapeShellArgs bins}; do ln -s ${pkgs.bash}/bin/bash "$out/bin/$b"; done
            printf '[Desktop Entry]\nName=%s\nExec=%s\n' ${pname} "${execLine}" > "$out/share/applications/${pname}.desktop"
          '';
      recordedDesktopEval =
        (import ../home/sandbox.nix {
          config = home;
          inherit lib;
          nixosConfig = laptop.config;
          pkgs = recordedPkgs // {
            google-chrome =
              mkAppFixture "google-chrome" (words "google-chrome google-chrome-stable")
                "$out/bin/google-chrome-stable %U";
            anytype = mkAppFixture "anytype" [ "anytype" ] "anytype %U";
          };
        }).config.content;
      desktopPathsToLink = words "/bin /libexec /etc/xdg/autostart /share/applications /share/dbus-1/services";
      recordedDesktopPackages = pkgs.buildEnv {
        name = "recorded-desktop-packages";
        paths = recordedDesktopEval.home.packages ++ [
          recordedDesktopEval.services.kdeconnect.content.package
        ];
        pathsToLink = desktopPathsToLink;
      };
      live = {
        inherit storeFile;
        bwrap = "${pkgs.bubblewrap}/bin/bwrap";
        real = wrappers pkgs // {
          tool = lib.getExe (
            import ./tool-sandbox.nix { inherit pkgs; } {
              package = fixture;
              project = false;
            }
          );
          seccomp = lib.getExe (bwrapLib {
            package = pkgs.python3;
            name = "python3";
            mode = "hermetic";
          });
          secretLive = lib.getExe (bwrapLib {
            package = pkgs.python3;
            name = "python3";
            mode = "hermetic";
            secretEnvironment = [ "BW_SESSION" ];
          });
          roFileArgs = lib.getExe (bwrapLib {
            package = fixture;
            mode = "scoped";
            roFileArgsUnder = words "$HOME/.gemini $HOME/.codex/generated_images";
            roBinds = words "$HOME/dev $PWD";
            rwBinds = words "$HOME/Pictures $HOME/share";
          });
        };
        realDevTools = {
          actionlint = lib.getExe realDevToolsSet.actionlint;
          nixfmt = lib.getExe realDevToolsSet.nixfmt;
          oranc = lib.getExe realDevToolsSet.oranc;
          singBox = lib.getExe realDevToolsSet.sing-box;
        };
      };
      contract = pkgs.writeText "sandbox-contract.json" (
        builtins.toJSON {
          inherit fixture recordedDesktopPackages sandboxDbusSessionConf;
          inherit (live)
            bwrap
            storeFile
            real
            realDevTools
            ;
          inherit (bwrapLib) bwrapExec immodulesCache;
          persistRoot = laptop.config.site.storage.persistRoot;
          kdeconnectExecStart = home.systemd.user.services.kdeconnect.Service.ExecStart;
          kdeconnectIndicatorExecStart = home.systemd.user.services.kdeconnect-indicator.Service.ExecStart;
          kdeconnectAutostartMask = home.xdg.configFile."autostart/org.kde.kdeconnect.daemon.desktop".text;
          firefoxDirectUserJs = home.xdg.configFile."mozilla/firefox-direct/user.js".text;
          mimeDefaults = home.xdg.mimeApps.defaultApplications;
          bashAliases = home.programs.bash.shellAliases;
          userPackages = pkgs.buildEnv {
            name = "sandbox-user-packages";
            paths = builtins.filter (
              pkg:
              builtins.elem (pkg.pname or "") (
                words "firefox imv libreoffice remmina kdeconnect-kde bitwarden-desktop mpv-with-scripts sqlitebrowser"
              )
              || builtins.elem (pkg.name or "") (words "firefox-origin firefox-direct bw")
            ) home.home.packages;
            pathsToLink = desktopPathsToLink;
          };
          terminfo = import ./terminfo.nix { inherit pkgs; };
          bat = lib.getExe home.programs.bat.package;
          sandboxSource = ../scripts/devtools/sandbox.py;
          runtime = pkgs.hello;
          tini = "${pkgs.tini}/bin/tini";
          adb = "${pkgs.android-tools}/bin/adb";
          adbWrapper = lib.getExe' hostAdb "adb";
          adbServerExecStart = laptop.config.systemd.user.services.adb-server.serviceConfig.ExecStart;
          systemctl = "${pkgs.systemd}/bin/systemctl";
          qrencode = lib.getExe (cliPackage "qrencode");
          qrencodePng = lib.getExe (cliPackage "qrencode-png");
          colmena = lib.getExe devTools.colmena;
          netcat = lib.getExe' pkgs.netcat-openbsd "nc";
          restic = lib.getExe devTools.restic;
          kittyDir = "${pkgs.kitty}/lib/kitty";
          bashInit = pkgs.writeText "sandbox-test-bashrc" home.programs.bash.initExtra;
          recordedDevTools = {
            actionlint = lib.getExe devTools.actionlint;
            nixfmt = lib.getExe devTools.nixfmt;
            oranc = lib.getExe devTools.oranc;
            singBox = lib.getExe devTools.sing-box;
          };
          recorded = wrappers recordedPkgs;
          wrangler = import ./wrangler.nix {
            pkgs = recordedPkgs // {
              wrangler = fixture;
            };
          };
          tool = toolFixture {
            extraWritablePaths = [ "$HOME/Downloads" ];
            roPaths = [ "$HOME/input" ];
            maskedRelPaths = [ "private" ];
            roCwdWritableSubdirs = [ "state" ];
            roCwdMarkers = [ "probe.toml" ];
            forwardSshAgent = true;
          };
          toolWithTerminfo = lib.getExe (toolFixture {
            extraEnvironment.TERMINFO_DIRS = "$CACHE/terminfo";
          });
          sway = "${pkgs.sway-unwrapped}/bin/sway";
          waylandInfo = "${pkgs.wayland-utils}/bin/wayland-info";
          mesa = pkgs.mesa;
          tzdata = pkgs.tzdata;
          xdgDbusProxy = "${pkgs.xdg-dbus-proxy}/bin/xdg-dbus-proxy";
          xwaylandSatellite = "${pkgs.xwayland-satellite}/bin/xwayland-satellite";
          fcitx5Gtk = pkgs.fcitx5-gtk;
          dbusDaemon = "${pkgs.dbus}/bin/dbus-daemon";
          gdbus = "${pkgs.glib}/bin/gdbus";
          desktopPrimitives = {
            gpu = lib.getExe (recordedBwrapLib {
              package = fixture;
              mode = "scoped";
              gpuDevices = true;
            });
            wayland = lib.getExe (recordedBwrapLib {
              package = fixture;
              mode = "scoped";
              waylandSocket = true;
              audioSocket = true;
              appId = "org.example.Probe";
              instanceId = "inst-42";
            });
            dbus = lib.getExe (recordedBwrapLib {
              package = fixture;
              mode = "scoped";
              dbus = {
                talk = words "org.fcitx.Fcitx5 org.freedesktop.Notifications";
                own = [ "org.example.Probe" ];
                portal = true;
              };
            });
            secretEnv = lib.getExe (recordedBwrapLib {
              package = fixture;
              mode = "hermetic";
              secretEnvironment = words "BW_SESSION MULTI_LINE_SECRET";
            });
            xwayland = lib.getExe (recordedBwrapLib {
              package = fixture;
              mode = "scoped";
              xwayland = true;
              appId = "org.example.X11App";
              rwBinds = [ "$TMPDIR" ];
            });
            xwaylandRwWork = lib.getExe (recordedBwrapLib {
              package = fixture;
              mode = "rw-work";
              xwayland = true;
            });
            desktopPackage = recordedBwrapLib.wrapDesktop {
              package = fixture;
              binaries = [ "sandbox-probe" ];
              optionalBinaries = words "optional missing";
              libexecBinaries = [ "kdeconnectd" ];
              optionalLibexecBinaries = [ "missing" ];
              waylandSocket = true;
              gpuDevices = true;
              extraArgs = [ "two words" ];
              binaryOverrides.kdeconnectd = {
                waylandSocket = false;
                extraArgs = [ "--daemon" ];
              };
            };
          };
        }
      );
    in
    assert roFullRejects && invalidConfigRejects && firejailEnableRejected;
    import ../tests/upgrade.nix
      {
        inherit pkgs;
        job = "sandbox";
        warnings = {
          adb = "ADB client service control or device listing differs";
          qr = "QR wrapper output format differs";
          pager = "bat terminal or pager presentation differs";
          marks = "Kitty or VTE shell markers or directory tracking differ";
          prompt = "Bash prompt status or elapsed time differs";
          git = "Bash prompt Git, backup or session indicator differs";
        };
      }
      (
        mode:
        pkgs.runCommand "sandbox-contracts"
          {
            inherit contract;
            passthru.liveContract = pkgs.writeText "sandbox-live.json" (builtins.toJSON live);
            nativeBuildInputs = [
              pkgs.python3
              pkgs.gitMinimal
              pkgs.util-linux
              home.programs.bash.package
            ];
          }
          ''
            mkdir -p tests/integration
            ${mode.setup}
            cp ${../tests/integration/bwrap_sandbox.py} tests/integration/bwrap_sandbox.py
            python3 -m tests.integration.bwrap_sandbox "$contract"
            ${mode.finish [ "sandbox" ]}
            touch "$out"
          ''
      );
  inherit (import ./vps-checks.nix { inherit inputs; }) vps;
  backup =
    mixedPythonCheck
      {
        job = "backup";
        steps = [
          "policy"
          "repository"
        ];
        warnings = {
          cancellation = "Restic check cancellation took at least ten seconds";
          delivery = "Backup notification text differs";
          spacing = "Heavy backup task spacing differs";
          power = "Maintenance started on battery";
          window = "Backup window boundary differs";
        };
      }
      "backup-behavior"
      [
        ../scripts/backup
        ../scripts/notifications
        ../tests/unit/test_backup.py
        ../tests/integration/backup.py
      ]
      [ python pkgs.restic ]
      ''
        python3 -m tests.unit.test_backup -v
        python3 -m tests.integration.backup -v
      '';
  identity =
    pythonCheck "identity-registration"
      [
        ../scripts/secrets
        ../tests/integration/secrets.py
        ../tests/fixtures/gpg_identity.py
        ../tests/fixtures/__init__.py
      ]
      [ python pkgs.sops pkgs.age pkgs.gnupg pkgs.git pkgs.openssh ]
      ''
        python3 -m tests.integration.secrets -v
      '';
  network =
    let
      mkVetoDir =
        name: opts:
        let
          rules = (import ../lib/lockdown.nix).bootVetoRulesets opts;
        in
        pkgs.linkFarm name (
          map
            (mode: {
              name = "${mode}.nft";
              path = pkgs.writeText "${name}-${mode}.nft" rules.${mode};
            })
            [
              "closed"
              "lock"
              "protect"
            ]
        );
      vetoNoTs = mkVetoDir "veto-rules-no-ts" { tailscale = false; };
      vetoTs = mkVetoDir "veto-rules-ts" {
        tailscale = true;
        tailscaleInterface = "tailscale0";
      };
    in
    mixedPythonCheck
      {
        job = "network";
        steps = [
          "policy"
          "dns"
          "routing"
        ];
        warnings = {
          diagnostic = "Network policy CLI diagnostic differs";
          restart = "Policy reload restarted an unchanged proxy";
          cache = "DNS cache lookup repeated upstream queries";
        };
      }
      "network-protocol-tests"
      [
        ../scripts/network
        ../data/network/purposes.toml
        ../data/network/dns-upstreams.toml
        ../tests/unit/test_network.py
        ../tests/vm/network_common.py
        ../tests/vm/notifications.py
        ../tests/integration/dns.py
        ../tests/integration/network.py
        ../tests/fixtures/__init__.py
        ../tests/fixtures/dns_fixture.py
        ../tests/fixtures/dns_stack.py
        ../tests/fixtures/network_fixture.py
        ../tests/fixtures/vm_network_fixture.py
      ]
      [
        python
        pkgs.curl
        pkgs.jq
        pkgs.hujsonfmt
        pkgs.sing-box
        (import ./route-regex.nix { inherit pkgs; })
        pkgs.dnsdist
        pkgs.wireguard-tools
        pkgs.openssl
        (pkgs.writeShellScriptBin "network-test-nft" ''
          export LD_PRELOAD=${pkgs.lklWithFirewall.lib}/lib/liblkl-hijack.so
          exec ${pkgs.python3.withPackages (p: [ p.nftables ])}/bin/python3 "$@"
        '')
      ]
      ''
        report=$out
        if [[ -d $out ]]; then report=$out/protocols; fi
        VETO_RULES_NO_TS=${vetoNoTs} VETO_RULES_TS=${vetoTs} PATH=${pkgs.bashInteractive}/bin:$PATH python3 -m tests.unit.test_network -v
        python3 -m tests.integration.dns --dnsdist ${pkgs.dnsdist}/bin/dnsdist > "$report"
        python3 -m tests.integration.network --sing-box ${pkgs.sing-box}/bin/sing-box --template ${policy} --purpose-policy ${purposePolicy} --dnsdist ${pkgs.dnsdist}/bin/dnsdist >> "$report"
      '';
  desktop = import ../tests/desktop.nix {
    inherit pkgs userName;
    config = laptop.config;
  };
  e2e = pkgs.linkFarm "nixos-vm-tests" (
    map ({ name, value }: {
      inherit name;
      path = value;
    }) allVmChecks
  );
}
// builtins.listToAttrs allVmChecks
// import ../tests/configuration.nix {
  inherit
    pkgs
    inputs
    laptop
    userName
    ;
}
