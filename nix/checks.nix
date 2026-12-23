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
              file: file.hasExt "py" || file.hasExt "toml" || file.hasExt "json"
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
  collector = (pkgs.formats.json { }).generate "dns-collector.json" (
    import ../lib/dns-collector.nix { }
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
      recordedPkgs = pkgs // {
        bubblewrap = recorder;
      };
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
      profile = pkgs.writeText "sandbox-probe.profile" "quiet\n";
      toolFixture =
        opts:
        import ./tool-sandbox.nix { pkgs = recordedPkgs; } (
          {
            package = fixture;
            passEnvironment = [ "TERMINFO_DIRS" ];
          }
          // opts
        );
      firejail =
        privateEtc:
        import ./firejail.nix { inherit pkgs; } {
          package = fixture;
          inherit profile privateEtc;
          binaries = [ "sandbox-probe" ];
          optionalBinaries = [
            "optional"
            "missing"
          ];
          libexecBinaries = pkgs.lib.optional privateEtc "kdeconnectd";
          optionalLibexecBinaries = [ "missing" ] ++ pkgs.lib.optional (!privateEtc) "kdeconnectd";
          arguments = [ "two words" ];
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
          inherit fixture profile;
          inherit (live)
            bwrap
            storeFile
            real
            realDevTools
            ;
          persistRoot = laptop.config.site.storage.persistRoot;
          firejailProfiles = home.site.sandbox.firejailProfiles;
          kdeconnectIndicatorExecStart = home.systemd.user.services.kdeconnect-indicator.Service.ExecStart;
          userPackages = pkgs.buildEnv {
            name = "sandbox-user-packages";
            paths = builtins.filter (
              pkg:
              builtins.elem (pkg.pname or (pkgs.lib.getName pkg)) [
                "firefox"
                "feh"
                "libreoffice"
                "remmina"
                "kdeconnect-kde"
              ]
            ) home.home.packages;
            pathsToLink = [
              "/bin"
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
          privateEtc = firejail true;
          hostEtc = firejail false;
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
        }
      );
    in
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
          client_log = "Client dnstap response or rule metadata differs";
          upstream_log = "Upstream dnstap response or protocol differs";
          purpose_log = "DNS purpose trace does not identify the observed exit";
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
        pkgs.dnsproxy
        pkgs.dns-collector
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
        python3 -m tests.unit.test_network -v
        python3 -m tests.integration.dns --dnsdist ${pkgs.dnsdist}/bin/dnsdist --dnsproxy ${pkgs.dnsproxy}/bin/dnsproxy --dnscollector ${pkgs.dns-collector}/bin/go-dnscollector --collector-template ${collector} > "$report"
        python3 -m tests.integration.network --sing-box ${pkgs.sing-box}/bin/sing-box --template ${policy} --purpose-policy ${purposePolicy} --dnsdist ${pkgs.dnsdist}/bin/dnsdist --dnsproxy ${pkgs.dnsproxy}/bin/dnsproxy --dnscollector ${pkgs.dns-collector}/bin/go-dnscollector --collector-template ${collector} >> "$report"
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
