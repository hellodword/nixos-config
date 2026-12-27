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
      execRecorder = pkgs.writeShellScriptBin "bwrap" ''
        if [[ -n ''${BWRAP_TEST_ARGS_OUT:-} ]]; then
          printf '%s\0' "$PPID" "$@" > "$BWRAP_TEST_ARGS_OUT"
        fi
        declare -A env_map=()
        declare -A ro_binds=()
        info_fd=""
        while (( $# )); do
          case $1 in
            --) shift; break ;;
            --info-fd) info_fd=$2; shift 2 ;;
            --setenv) env_map["$2"]=$3; shift 3 ;;
            --ro-bind) ro_binds["$3"]=$2; shift 3 ;;
            --ro-bind-data) eval "exec ''${2}<&-"; shift 3 ;;
            --bind|--dev-bind|--symlink) shift 3 ;;
            --cap-drop|--tmpfs|--proc|--dev|--dir|--perms|--remount-ro|--chdir) shift 2 ;;
            *) shift ;;
          esac
        done
        if [[ -n $info_fd ]]; then
          printf '{"child-pid": %d}\n' "$$" >&"$info_fd"
          eval "exec ''${info_fd}>&-"
        fi
        rt=''${env_map[XDG_RUNTIME_DIR]:-}
        if [[ -n ''${BWRAP_TEST_USE_BOUND_SOCKETS:-} && -n $rt ]]; then
          if [[ -n ''${ro_binds["$rt/wayland-0"]:-} ]]; then
            env_map[BWRAP_SANDBOX_WAYLAND_DISPLAY]=''${env_map[WAYLAND_DISPLAY]:-}
            env_map[WAYLAND_DISPLAY]=''${ro_binds["$rt/wayland-0"]}
          fi
          if [[ -n ''${ro_binds["$rt/bus"]:-} ]]; then
            env_map[BWRAP_SANDBOX_DBUS_ADDRESS]=''${env_map[DBUS_SESSION_BUS_ADDRESS]:-}
            env_map[DBUS_SESSION_BUS_ADDRESS]="unix:path=''${ro_binds["$rt/bus"]}"
          fi
        fi
        if [[ -n ''${BWRAP_TEST_SEALS_OUT:-} && ''${1:-} == *-bwrap-secret-env ]]; then
          ${pkgs.python3}/bin/python3 -c '
        import fcntl, json, sys
        from pathlib import Path
        fd = int(sys.argv[1])
        seals = fcntl.fcntl(fd, fcntl.F_GET_SEALS)
        Path(sys.argv[2]).write_text(json.dumps({"fd": fd, "seals": seals}))
        ' "$2" "$BWRAP_TEST_SEALS_OUT"
        fi
        env_args=()
        for k in "''${!env_map[@]}"; do
          env_args+=("$k=''${env_map[$k]}")
        done
        exec ${pkgs.coreutils}/bin/env -i TINI_SUBREAPER=1 "''${env_args[@]}" "$@"
      '';
      recordedPkgs = pkgs // {
        bubblewrap = recorder;
      };
      execMockPkgs = pkgs // {
        bubblewrap = execRecorder;
      };
      bwrapLib = import ./bwrap.nix { inherit pkgs; };
      recordedBwrapLib = import ./bwrap.nix { pkgs = recordedPkgs; };
      execMockBwrapLib = import ./bwrap.nix { pkgs = execMockPkgs; };
      roFullRejects =
        builtins.all
          (
            badOpts:
            !(builtins.tryEval (
              (bwrapLib (
                {
                  package = fixture;
                  mode = "ro-full";
                }
                // badOpts
              )).drvPath
            )).success
          )
          [
            { gpuDevices = true; }
            { waylandSocket = true; }
            { xwayland = true; }
            { dbus = { }; }
            { disableUserns = false; }
            { roFileArgsUnder = [ "$HOME/.gemini" ]; }
          ];
      invalidConfigRejects =
        builtins.all
          (
            badOpts:
            !(builtins.tryEval (
              (bwrapLib (
                {
                  package = fixture;
                  mode = "scoped";
                }
                // badOpts
              )).drvPath
            )).success
          )
          [
            {
              dbus = {
                unknownKey = true;
              };
            }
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
          ];
      firejailEnableRejected =
        let
          eval = import ../home/sandbox.nix {
            config = home;
            inherit (pkgs) lib;
            inherit pkgs;
            nixosConfig = laptop.config // {
              programs = (laptop.config.programs or { }) // {
                firejail = {
                  enable = true;
                };
              };
            };
          };
        in
        !(builtins.all (a: a.assertion) eval.config.content.assertions);
      waylandTestHelper =
        let
          protocolXml = "${pkgs.wayland-protocols}/share/wayland-protocols/staging/security-context/security-context-v1.xml";
        in
        pkgs.runCommandCC "wayland-secctx-test-helper"
          {
            nativeBuildInputs = [ pkgs.buildPackages.wayland-scanner ];
            buildInputs = [ pkgs.wayland ];
          }
          ''
            wayland-scanner client-header ${protocolXml} security-context-v1-client-protocol.h
            wayland-scanner server-header ${protocolXml} security-context-v1-server-protocol.h
            wayland-scanner private-code ${protocolXml} security-context-v1-protocol.c
            "$CC" -std=c11 -O2 -Wall -Wextra -Werror -I. \
              ${../tests/fixtures/wayland_secctx_compositor.c} \
              security-context-v1-protocol.c \
              -lwayland-server -lwayland-client -o "$out"
          '';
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
        name: pkgs.lib.findFirst (pkg: pkg.name == name) (throw "missing CLI package ${name}") cliPackages;
      hostAdb = pkgs.lib.findFirst (
        pkg: (pkg.name or "") == "adb"
      ) (throw "missing host adb wrapper") laptop.config.environment.systemPackages;
      storeFile = pkgs.writeText "sandbox-store-input" "fixture data\n";
      modes = {
        hermetic = { };
        ro-full = { };
        ro-host = {
          network = true;
        };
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
          passEnvironment = [
            "SSH_AUTH_SOCK"
            "TERMINFO_DIRS"
          ];
          extraEnvironment.FIXED_VALUE = "declared $value";
        };
        scoped-ro-cwd = {
          mode = "scoped";
          roBinds = [
            "$PWD"
            "$TMPDIR"
          ];
        };
        scoped-rw-cwd = {
          mode = "scoped";
          rwBinds = [
            "$PWD"
            "$TMPDIR"
          ];
        };
        scoped-nested-grants = {
          mode = "scoped";
          rwBinds = [ "$HOME" ];
          roBinds = [
            "$HOME/.codex/checkout"
            "$PWD/.secrets/granted"
          ];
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
          passEnvironment = [
            "BW_SESSION"
            "TERMINFO_DIRS"
          ];
          extraEnvironment.TERMINFO_DIRS = "/tmp/terminfo";
        };
      };
      wrappers =
        packages:
        pkgs.lib.mapAttrs (
          key: opts:
          let
            wrapper = import ./bwrap.nix { pkgs = packages; } (
              {
                package = fixture;
                runtime = [ pkgs.hello ];
                storePaths = [ storeFile ];
                extraArgs = [
                  "--noprofile"
                  "--norc"
                ];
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
      chromeFixture =
        pkgs.runCommand "google-chrome-fixture-1"
          {
            pname = "google-chrome";
            version = "1";
          }
          ''
            mkdir -p "$out"/{bin,share/applications}
            ln -s ${pkgs.bash}/bin/bash "$out/bin/google-chrome"
            ln -s ${pkgs.bash}/bin/bash "$out/bin/google-chrome-stable"
            cat > "$out/share/applications/google-chrome.desktop" <<EOF
            [Desktop Entry]
            Name=Google Chrome
            Exec=$out/bin/google-chrome-stable %U
            EOF
          '';
      anytypeFixture =
        pkgs.runCommand "anytype-fixture-1"
          {
            pname = "anytype";
            version = "1";
          }
          ''
            mkdir -p "$out"/{bin,share/applications}
            ln -s ${pkgs.bash}/bin/bash "$out/bin/anytype"
            cat > "$out/share/applications/anytype.desktop" <<EOF
            [Desktop Entry]
            Name=Anytype
            Exec=anytype %U
            EOF
          '';
      recordedDesktopEval =
        (import ../home/sandbox.nix {
          config = home;
          inherit (pkgs) lib;
          nixosConfig = laptop.config;
          pkgs = recordedPkgs // {
            google-chrome = chromeFixture;
            anytype = anytypeFixture;
          };
        }).config.content;
      recordedDesktopPackages = pkgs.buildEnv {
        name = "recorded-desktop-packages";
        paths = recordedDesktopEval.home.packages ++ [
          recordedDesktopEval.services.kdeconnect.content.package
        ];
        pathsToLink = [
          "/bin"
          "/libexec"
          "/etc/xdg/autostart"
          "/share/applications"
          "/share/dbus-1/services"
        ];
      };
      live = {
        inherit storeFile;
        bwrap = "${pkgs.bubblewrap}/bin/bwrap";
        real = wrappers pkgs // {
          tool = pkgs.lib.getExe (
            import ./tool-sandbox.nix { inherit pkgs; } {
              package = fixture;
              project = false;
            }
          );
          roFileArgs = pkgs.lib.getExe (bwrapLib {
            package = fixture;
            mode = "scoped";
            roFileArgsUnder = [
              "$HOME/.gemini"
              "$HOME/.codex/generated_images"
            ];
            roBinds = [
              "$HOME/dev"
              "$PWD"
            ];
            rwBinds = [
              "$HOME/Pictures"
              "$HOME/share"
            ];
          });
        };
        realDevTools = {
          actionlint = pkgs.lib.getExe realDevToolsSet.actionlint;
          nixfmt = pkgs.lib.getExe realDevToolsSet.nixfmt;
          oranc = pkgs.lib.getExe realDevToolsSet.oranc;
          singBox = pkgs.lib.getExe realDevToolsSet.sing-box;
        };
      };
      contract = pkgs.writeText "sandbox-contract.json" (
        builtins.toJSON {
          inherit fixture recordedDesktopPackages;
          inherit (live)
            bwrap
            storeFile
            real
            realDevTools
            ;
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
              builtins.elem (pkg.pname or "") [
                "firefox"
                "imv"
                "libreoffice"
                "remmina"
                "kdeconnect-kde"
                "bitwarden-desktop"
                "mpv-with-scripts"
                "sqlitebrowser"
              ]
              || builtins.elem (pkg.name or "") [
                "firefox-origin"
                "firefox-direct"
                "bw"
              ]
            ) home.home.packages;
            pathsToLink = [
              "/bin"
              "/libexec"
              "/etc/xdg/autostart"
              "/share/applications"
              "/share/dbus-1/services"
            ];
          };
          terminfo = import ./terminfo.nix { inherit pkgs; };
          bat = pkgs.lib.getExe home.programs.bat.package;
          sandboxSource = ../scripts/devtools/sandbox.py;
          runtime = pkgs.hello;
          tini = "${pkgs.tini}/bin/tini";
          adb = "${pkgs.android-tools}/bin/adb";
          adbWrapper = pkgs.lib.getExe' hostAdb "adb";
          adbServerExecStart = laptop.config.systemd.user.services.adb-server.serviceConfig.ExecStart;
          systemctl = "${pkgs.systemd}/bin/systemctl";
          realpath = "${pkgs.coreutils}/bin/realpath";
          qrencode = pkgs.lib.getExe (cliPackage "qrencode");
          qrencodePng = pkgs.lib.getExe (cliPackage "qrencode-png");
          colmena = pkgs.lib.getExe devTools.colmena;
          netcat = pkgs.lib.getExe' pkgs.netcat-openbsd "nc";
          restic = pkgs.lib.getExe devTools.restic;
          kittyDir = "${pkgs.kitty}/lib/kitty";
          bashInit = pkgs.writeText "sandbox-test-bashrc" home.programs.bash.initExtra;
          recordedDevTools = {
            actionlint = pkgs.lib.getExe devTools.actionlint;
            nixfmt = pkgs.lib.getExe devTools.nixfmt;
            oranc = pkgs.lib.getExe devTools.oranc;
            singBox = pkgs.lib.getExe devTools.sing-box;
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
          toolWithTerminfo = pkgs.lib.getExe (toolFixture {
            extraEnvironment.TERMINFO_DIRS = "$CACHE/terminfo";
          });
          inherit waylandTestHelper sandboxDbusSessionConf;
          inherit (bwrapLib)
            bwrapSecretEnv
            bwrapDbusLaunch
            bwrapXwaylandInit
            waylandSecctxLaunch
            immodulesCache
            ;
          mesa = pkgs.mesa;
          tzdata = pkgs.tzdata;
          xdgDbusProxy = "${pkgs.xdg-dbus-proxy}/bin/xdg-dbus-proxy";
          xwaylandSatellite = "${pkgs.xwayland-satellite}/bin/xwayland-satellite";
          fcitx5Gtk = pkgs.fcitx5-gtk;
          dbusDaemon = "${pkgs.dbus}/bin/dbus-daemon";
          gdbus = "${pkgs.glib}/bin/gdbus";
          desktopPrimitives = {
            gpu = pkgs.lib.getExe (recordedBwrapLib {
              package = fixture;
              mode = "scoped";
              gpuDevices = true;
            });
            wayland = pkgs.lib.getExe (execMockBwrapLib {
              package = fixture;
              mode = "scoped";
              waylandSocket = true;
              audioSocket = true;
              appId = "org.example.Probe";
              instanceId = "inst-42";
            });
            dbus = pkgs.lib.getExe (execMockBwrapLib {
              package = fixture;
              mode = "scoped";
              dbus = {
                talk = [
                  "org.fcitx.Fcitx5"
                  "org.freedesktop.Notifications"
                ];
                own = [ "org.example.Probe" ];
                portal = true;
              };
            });
            secretEnv = pkgs.lib.getExe (execMockBwrapLib {
              package = fixture;
              mode = "hermetic";
              secretEnvironment = [
                "BW_SESSION"
                "MULTI_LINE_SECRET"
              ];
            });
            xwayland = pkgs.lib.getExe (recordedBwrapLib {
              package = fixture;
              mode = "scoped";
              xwayland = true;
              appId = "org.example.X11App";
              rwBinds = [ "$TMPDIR" ];
            });
            xwaylandRwWork = pkgs.lib.getExe (recordedBwrapLib {
              package = fixture;
              mode = "rw-work";
              xwayland = true;
            });
            desktopPackage = recordedBwrapLib.wrapDesktop {
              package = fixture;
              binaries = [ "sandbox-probe" ];
              optionalBinaries = [
                "optional"
                "missing"
              ];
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
        PATH=${pkgs.bashInteractive}/bin:$PATH python3 -m tests.unit.test_network -v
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
