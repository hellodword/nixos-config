{
  pkgs,
  inputs,
  laptop,
  userName,
}:
let
  inherit (pkgs) lib;
  defaults = {
    dns = true;
    mullvad = true;
    proxy = true;
    backup = true;
    cache = true;
    hostStoreCache = true;
    devcontainerPrune = true;
    displayManager = true;
    browser = true;
    cli = true;
    tailscale = true;
    storage = {
      root = "/fixture-state";
      backupSource = "/fixture-state";
      ageKey = "/fixture-state/var/lib/sops-nix/keys.txt";
      device = "/dev/disk/by-label/fixture-state";
    };
    sessions = [ "sway" ];
  };
  minimalHeadless = inputs.nixpkgs.lib.nixosSystem {
    system = "x86_64-linux";
    specialArgs = { inherit inputs; };
    modules = [
      ../modules
      {
        system.stateVersion = "22.11";
        fileSystems."/" = {
          device = "none";
          fsType = "tmpfs";
        };
        boot.loader.grub.enable = false;
      }
    ];
  };
  cases = {
    full = {
      module.site.network.policyReadOnlyPaths = [ "/etc/ssl/certs/ca-bundle.crt" ];
    };
    laptop2 = {
      config = inputs.self.nixosConfigurations.laptop2.config;
      userName = "ubuntu";
      expected.storage = {
        root = "/persist";
        backupSource = "/persist";
        ageKey = "/persist/var/lib/sops-nix/keys.txt";
        device = "/dev/mapper/crypt0";
      };
    };
    headless = {
      warning = "Headless configuration or minimal system defaults are incompatible";
      module.site = {
        desktop.enable = lib.mkForce false;
        apps.enable = lib.mkForce false;
        productivity.enable = lib.mkForce false;
      };
      expected = {
        displayManager = false;
        browser = false;
        sessions = [ ];
      };
    };
    network-off = {
      warning = "Configuration with networking disabled is incompatible";
      module.site.network.enable = lib.mkForce false;
      expected = {
        dns = false;
        mullvad = false;
        proxy = false;
      };
    };
  };
  evaluate =
    name: spec:
    let
      config = spec.config or (laptop.extendModules { modules = [ (spec.module or { }) ]; }).config;
      primaryUserName = spec.userName or userName;
      primaryUser = config.users.users.${primaryUserName};
      inherit (config.site.network) policyReadOnlyPaths;
      actual = {
        dns = config.systemd.services ? site-dns;
        tailscale = config.systemd.services ? tailscaled;
        storage = {
          root = config.site.storage.persistRoot;
          backupSource = config.site.backup.source;
          ageKey = config.sops.age.keyFile;
          device = config.fileSystems.${config.site.storage.persistRoot}.device;
        };
        mullvad = config.systemd.services ? mullvad-daemon;
        proxy = (config.systemd.services.sing-box.serviceConfig or { }) ? ExecStart;
        backup = config.systemd.services ? site-backup-b2-backup;
        cache = config.systemd.services ? oranc;
        hostStoreCache = config.systemd.services ? harmonia;
        devcontainerPrune = config.systemd.timers ? site-devcontainer-cache-prune;
        displayManager = config.systemd.services ? display-manager;
        browser = config.programs.chromium.enable;
        cli =
          config.programs.gnupg.agent.enable
          && builtins.any (p: (p.pname or p.name or "") == "nix-locate") config.environment.systemPackages;
        sessions = lib.optional config.programs.sway.enable "sway";
      };
      expected = defaults // (spec.expected or { });
      requiredFields = attrs: removeAttrs attrs (builtins.attrNames spec.expected);
      minimalDefault = name != "headless" || !minimalHeadless.config.site.home.enable;
      mismatch = "${name}: system configuration differs from the expected combination";
      systems = [ config ] ++ lib.optional (name == "headless") minimalHeadless.config;
      combination = builtins.deepSeq [ actual minimalDefault ] (actual == expected && minimalDefault);
      job = "configuration-${name}";
      ownershipValid = lib.all (
        persistence:
        lib.all (
          entry:
          builtins.hasAttr entry.user config.users.users && builtins.hasAttr entry.group config.users.groups
        ) persistence.directories
      ) (builtins.attrValues config.environment.persistence);
    in
    assert lib.assertMsg (spec ? warning -> requiredFields actual == requiredFields expected) mismatch;
    assert lib.assertMsg ownershipValid "${name}: persistence refers to an unknown user or group";
    assert lib.assertMsg (
      config.site.core.enable
      -> (
        primaryUser.group == primaryUserName
        && (primaryUser.uid != null -> config.users.groups.${primaryUserName}.gid == primaryUser.uid)
      )
    ) "${name}: the primary group for ${primaryUserName} must match its name and configured UID";
    assert lib.assertMsg (
      config.site.desktop.enable -> builtins.elem pkgs.kdePackages.kwallet-pam config.systemd.packages
    ) "${name}: the desktop session requires plasma-kwallet-pam.service";
    assert lib.assertMsg (
      config.site.network.enable
      ->
        (config.systemd.services.sing-box.serviceConfig.BindReadOnlyPaths or null)
        == (if policyReadOnlyPaths == [ ] then null else policyReadOnlyPaths)
    ) "${name}: policyReadOnlyPaths must reach sing-box.service";
    assert lib.assertMsg (
      config.site.network.enable
      -> builtins.elem "site-network-address-family.service" config.systemd.services.site-network-connect.after
    ) "${name}: the address family must be initialized before site-network-connect.service";
    builtins.deepSeq (map (cfg: cfg.system.build.toplevel.drvPath) systems) (
      let
        strict =
          assert lib.assertMsg (actual == expected) mismatch;
          assert lib.assertMsg minimalDefault
            "minimal headless system should leave site.home.enable disabled";
          if name != "full" then
            pkgs.writeTextFile {
              name = "${job}.json";
              text = builtins.toJSON { inherit name actual; };
              checkPhase = lib.optionalString (name == "laptop2") ''
                test -s ${config.systemd.units."nftables.service".unit}/nftables.service
              '';
            }
          else
            pkgs.runCommand "configuration-${name}.json"
              {
                scenario = pkgs.writeText "scenario.json" (builtins.toJSON { inherit name actual; });
                credentials = config.system.build.sops-nix-manifest;
                loginCredentials = config.system.build.sops-nix-users-manifest;
                userUnits = config.environment.etc."systemd/user".source;
              }
              ''
                cp "$scenario" "$out"
                test -f "$userUnits/plasma-kwallet-pam.service"
                ${config.sops.validationPackage}/bin/sops-install-secrets -check-mode=sopsfile "$credentials"
                ${config.sops.validationPackage}/bin/sops-install-secrets -check-mode=sopsfile "$loginCredentials"
              '';
      in
      if !(spec ? warning) then
        strict
      else
        import ./upgrade.nix
          {
            inherit pkgs job;
            warnings.combination = spec.warning;
          }
          (
            mode:
            if mode.upgrade then
              pkgs.runCommand job { nativeBuildInputs = [ pkgs.python3 ]; } ''
                mkdir -p "$out"
                python3 - "$out" <<'PY'
                from runpy import run_path
                import sys

                checks = run_path("${mode.module}")["checks"]
                checks.expect(${if combination then "True" else "False"}, "combination")
                checks.write(sys.argv[1])
                PY
              ''
            else
              lib.lazyDerivation { derivation = strict; }
          )
    );
in
lib.mapAttrs' (name: spec: lib.nameValuePair "configuration-${name}" (evaluate name spec)) cases
// {
  git-backup =
    let
      hmUser = laptop.config.home-manager.users.${userName};
      gitTools = builtins.filter (
        pkg:
        builtins.elem (pkg.name or "") [
          "git-backup"
          "git-signing"
        ]
      ) hmUser.home.packages;
    in
    pkgs.runCommand "git-backup"
      {
        nativeBuildInputs = [
          pkgs.git
          pkgs.bash
        ]
        ++ gitTools;
      }
      ''
        export HOME="$TMPDIR/home" GIT_CONFIG_NOSYSTEM=1
        mkdir -p "$HOME"
        git init --bare upstream
        git init work
        cd work
        git config user.name Fixture
        git config user.email fixture@example.invalid
        git remote add origin "$NIX_BUILD_TOP/upstream"
        mkdir -p sub
        (cd sub && git backup project)
        for revision in first second; do
          echo "$revision" > document
          git add document
          git commit -m "$revision"
          git push origin HEAD:refs/heads/main
          test "$(git rev-parse HEAD)" = "$(git --git-dir="$HOME/backups/git/project" rev-parse refs/heads/main)"
          test "$(git rev-parse HEAD)" = "$(git --git-dir="$NIX_BUILD_TOP/upstream" rev-parse refs/heads/main)"
        done
        git remote remove origin
        git remote remove laptop-git-backup
        git backup -f local-only
        git push laptop-git-backup HEAD:refs/heads/main
        test "$(git rev-parse HEAD)" = "$(git --git-dir="$HOME/backups/git/local-only" rev-parse refs/heads/main)"

        if git signing; then
          echo "git signing accepted a missing signing key" >&2
          exit 1
        fi
        if git config --get commit.gpgsign || git config --get tag.gpgsign; then
          echo "git signing changed settings without a signing key" >&2
          exit 1
        fi
        git config --global user.signingkey fixture@example.invalid
        git signing
        test "$(git config --local --bool --get commit.gpgsign)" = true
        test "$(git config --local --bool --get tag.gpgsign)" = true
        touch "$out"
      '';
}
