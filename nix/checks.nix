{
  pkgs,
  inputs,
  laptop,
  userName,
}:
let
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
        printf '%s\0' "$$" "$@"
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
      cliPackages =
        (import ../home/cli-packages.nix {
          pkgs = recordedPkgs // {
            docker = pkgs.writeShellScriptBin "docker" ''
              [[ $# == 3 && $1 == image && $2 == inspect ]] || exit 1
              printf '%s\n' "$DOCKER_INSPECT_JSON"
            '';
          };
        }).home.packages;
      cliPackage =
        name: pkgs.lib.findFirst (pkg: pkg.name == name) (throw "missing CLI package ${name}") cliPackages;
      hostAdb = pkgs.lib.findFirst (
        pkg: (pkg.name or "") == "adb"
      ) (throw "missing host adb wrapper") laptop.config.environment.systemPackages;
      storeFile = pkgs.writeText "sandbox-store-input" "fixture data\n";
      modes = {
        hermetic = { };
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
          passEnvironment = [ "SSH_AUTH_SOCK" ];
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
          dieWithParent = false;
        };
        host-pid-network = {
          mode = "hermetic";
          unsharePid = false;
          network = true;
          passEnvironment = [ "BW_SESSION" ];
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
      contract = pkgs.writeText "sandbox-contract.json" (
        builtins.toJSON {
          inherit fixture profile storeFile;
          sandboxSource = ../scripts/devtools/sandbox.py;
          runtime = pkgs.hello;
          bwrap = "${pkgs.bubblewrap}/bin/bwrap";
          adb = "${pkgs.android-tools}/bin/adb";
          adbWrapper = pkgs.lib.getExe' hostAdb "adb";
          adbServerExecStart = laptop.config.systemd.user.services.adb-server.serviceConfig.ExecStart;
          systemctl = "${pkgs.systemd}/bin/systemctl";
          realpath = "${pkgs.coreutils}/bin/realpath";
          devc = pkgs.lib.getExe' (cliPackage "devc-suite") "devc";
          qrencode = pkgs.lib.getExe (cliPackage "qrencode");
          qrencodePng = pkgs.lib.getExe (cliPackage "qrencode-png");
          colmena = pkgs.lib.getExe devTools.colmena;
          netcat = pkgs.lib.getExe' pkgs.netcat-openbsd "nc";
          restic = pkgs.lib.getExe devTools.restic;
          kittyDir = "${pkgs.kitty}/lib/kitty";
          bashInit =
            pkgs.writeText "sandbox-test-bashrc"
              laptop.config.home-manager.users.${userName}.programs.bash.initExtra;
          real = wrappers pkgs;
          recorded = wrappers recordedPkgs;
          privateEtc = firejail true;
          hostEtc = firejail false;
          wrangler = import ./wrangler.nix {
            pkgs = recordedPkgs // {
              wrangler = fixture;
            };
          };
          tool = import ./tool-sandbox.nix { pkgs = recordedPkgs; } {
            package = fixture;
            extraWritablePaths = [ "$HOME/Downloads" ];
            roPaths = [ "$HOME/input" ];
            maskedRelPaths = [ "private" ];
            roCwdWritableSubdirs = [ "state" ];
            roCwdMarkers = [ "probe.toml" ];
            forwardSshAgent = true;
          };
        }
      );
    in
    pkgs.runCommand "sandbox-contracts"
      {
        nativeBuildInputs = [
          pkgs.python3
          pkgs.gitMinimal
          pkgs.util-linux
          pkgs.bash
          pkgs.starship
        ];
      }
      ''
        python3 ${../tests/integration/bwrap_sandbox.py} ${contract}
        touch "$out"
      '';
  inherit (import ./vps-checks.nix { inherit inputs; }) vps vm-vps;
  backup =
    pythonCheck "backup-behavior"
      [
        ../scripts/backup
        ../scripts/notifications
        ../tests/unit/test_backup.py
        ../tests/integration/backup.py
      ]
      [ python pkgs.restic ]
      ''
        python3 -m unittest tests.unit.test_backup -v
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
    pythonCheck "network-protocol-tests"
      [
        ../scripts/network
        ../data/network/purposes.toml
        ../data/network/dns-upstreams.toml
        ../tests/unit/test_network.py
        ../tests/integration/dns.py
        ../tests/integration/network.py
        ../tests/fixtures/__init__.py
        ../tests/fixtures/dns_fixture.py
        ../tests/fixtures/dns_stack.py
        ../tests/fixtures/network_fixture.py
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
      ]
      ''
        python3 -m unittest tests.unit.test_network -v
        python3 -m tests.integration.dns --dnsdist ${pkgs.dnsdist}/bin/dnsdist --dnsproxy ${pkgs.dnsproxy}/bin/dnsproxy --dnscollector ${pkgs.dns-collector}/bin/go-dnscollector --collector-template ${collector} > $out
        python3 -m tests.integration.network --sing-box ${pkgs.sing-box}/bin/sing-box --template ${policy} --purpose-policy ${purposePolicy} --dnsdist ${pkgs.dnsdist}/bin/dnsdist --dnsproxy ${pkgs.dnsproxy}/bin/dnsproxy --dnscollector ${pkgs.dns-collector}/bin/go-dnscollector --collector-template ${collector} >> $out
      '';
  desktop = import ../tests/desktop.nix {
    inherit pkgs userName;
    config = laptop.config;
  };
  vm-network-dns = inputs.infra.lib.testing.mkTest pkgs (
    import ../tests/vm/network.nix {
      inherit inputs;
      mode = "dns";
    }
  );
  vm-network = inputs.infra.lib.testing.mkTest pkgs (
    import ../tests/vm/network.nix {
      inherit inputs;
      mode = "lockdown";
    }
  );
  vm-desktop-sway = inputs.infra.lib.testing.mkTest pkgs (
    import ../tests/vm/desktop.nix {
      inherit inputs;
      session = "sway";
    }
  );
  vm-desktop-plasma = inputs.infra.lib.testing.mkTest pkgs (
    import ../tests/vm/desktop.nix {
      inherit inputs;
      session = "plasma";
    }
  );
  vm-applications-sway = inputs.infra.lib.testing.mkTest pkgs (
    import ../tests/vm/applications.nix {
      inherit inputs;
      session = "sway";
    }
  );
  vm-applications-plasma = inputs.infra.lib.testing.mkTest pkgs (
    import ../tests/vm/applications.nix {
      inherit inputs;
      session = "plasma";
    }
  );
  vm-backup = inputs.infra.lib.testing.mkTest pkgs (
    import ../tests/vm/backup.nix { inherit inputs; }
  );
  vm-files = inputs.infra.lib.testing.mkTest pkgs (import ../tests/vm/files.nix { inherit inputs; });
  e2e = pkgs.linkFarm "nixos-vm-tests" (
    map
      (name: {
        inherit name;
        path = builtins.getAttr name {
          inherit
            vm-network-dns
            vm-network
            vm-desktop-sway
            vm-desktop-plasma
            vm-applications-sway
            vm-applications-plasma
            vm-backup
            vm-files
            vm-vps
            ;
        };
      })
      [
        "vm-network-dns"
        "vm-network"
        "vm-desktop-sway"
        "vm-desktop-plasma"
        "vm-applications-sway"
        "vm-applications-plasma"
        "vm-backup"
        "vm-files"
        "vm-vps"
      ]
  );
}
// import ../tests/configuration.nix {
  inherit
    pkgs
    inputs
    laptop
    userName
    ;
}
