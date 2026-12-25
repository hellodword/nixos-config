# Declarative outputs.lib.ci contract for laptop and remote scopes and multi-lane updates.
{
  self,
  inputs,
  vmChecks,
  system ? "x86_64-linux",
}:
let
  inherit (inputs.nixpkgs) lib;
  inherit (inputs.infra.lib.ci) mkProject;
  cacheConfig = import ./cache-config.nix;
  cacheIdentity = inputs.infra.lib.cache.coreIdentity;
  checks = self.checks.${system};

  vmGroups = map (
    { name, value }: {
      inherit name;
      maxJobs = 1;
      checks.${name} = value;
    }
  );

  allVMs = map (check: check.name) (vmChecks.laptop ++ vmChecks.remote);

  laptopCheckNames = lib.filter (
    name:
    !(lib.elem name (
      [
        "e2e"
        "lint"
      ]
      ++ allVMs
    ))
  ) (builtins.attrNames checks);

  sharedProducts = {
    oranc = self.packages.${system}.oranc;
    ci-tools = inputs.infra.packages.${system}.ci-tools;
  };

  upgradeChecks = builtins.mapAttrs (_: value: value.upgrade or value);
  upgradeScope =
    _: scope:
    scope
    // {
      build = upgradeChecks (scope.build // { inherit (checks) lint; });
      vmGroups = map (group: group // { checks = upgradeChecks group.checks; }) scope.vmGroups;
    };
  projectWithUpgrades =
    spec:
    let
      upgraded = mkProject (spec // { scopes = builtins.mapAttrs upgradeScope spec.scopes; });
    in
    mkProject spec
    // {
      upgradeScopes = builtins.mapAttrs (
        name: scope:
        scope
        // {
          prechecks = {
            cache = {
              order = "Incremental publication was delayed or out of priority order";
              reuse = "Cache or concurrent build reuse was less efficient";
              metrics = "Cache counts or build timings were inaccurate";
              annotation = "The build error annotation was delayed";
            };
            updates.display = "CI query or update summary was incomplete";
          }
          // lib.optionalAttrs (name == "laptop") {
            rule_sets = {
              download = "An online rule source was unavailable";
              compatibility = "An online rule set was incompatible with the client";
            };
          };
        }
      ) upgraded.scopes;
    };
in
projectWithUpgrades {
  flake = self;
  inherit inputs cacheConfig;
  defaultScope = "laptop";
  subflakes."./infra" = {
    inherit (inputs.infra) inputs;
    lockFile = inputs.infra + "/flake.lock";
    lockfileRel = "infra/flake.lock";
  };

  scopes = {
    laptop = {
      description = "Laptop NixOS host, Home Manager environment, non-VM checks, and desktop/network/application VM suites";
      inherit system cacheIdentity;
      buildName = "dependencies";
      driverKvm = true;
      build =
        sharedProducts
        // {
          inherit (checks) lint;
          system = self.nixosConfigurations.laptop2.config.system.build.toplevel;
          dev-shell = self.devShells.${system}.laptop;
        }
        // lib.genAttrs laptopCheckNames (name: checks.${name});
      vmGroups = vmGroups vmChecks.laptop;
      cachePolicy = import ./cache-policy.nix {
        flake = self;
        hostName = "laptop2";
        scope = "laptop";
      };
    };

    remote = {
      description = "VPS bootstrap images, Colmena deployment environment, protocol checks, and VPS deployment VM suite";
      inherit system cacheIdentity;
      privateCacheIdentity = null;
      buildName = "dependencies";
      driverKvm = true;
      driverGroupName = "vm-vps-driver";
      build = sharedProducts // {
        dev-shell = self.devShells.${system}.vps;
        inherit (self.packages.${system}) wrangler;
        inherit (checks) vps;
      };
      vmGroups = vmGroups vmChecks.remote;
      cachePolicy = import ./cache-policy.nix {
        flake = self;
        hostName = null;
        scope = "remote";
      };
    };
  };

  update = {
    lanes = [
      {
        name = "remote";
        description = "VPS nixpkgs, Colmena deployment tool, and Cloudflare IP ranges";
        scope = "remote";
        inputs = [
          "nixpkgs-remote"
          "colmena"
          "cloudflare-ips-v4"
          "cloudflare-ips-v6"
        ];
        commitTitle = "chore: update remote flake inputs";
        branchPrefix = "automation/flake-update-remote";
      }
      {
        name = "laptop-addons";
        description = "Browser/input/index addons and sing-box routing rule snapshots";
        scope = "laptop";
        inputs = [
          "arkenfox-userjs"
          "reproducible-violentmonkey"
          "catppuccin-fcitx5"
          "nix-index-database"
          "sing-box-geosite"
          "sing-box-geoip"
        ];
        ignoreOnlyInputs = [
          "sing-box-geosite"
          "sing-box-geoip"
        ];
        commitTitle = "chore: update laptop addon flake inputs";
        branchPrefix = "automation/flake-update-laptop-addons";
      }
      {
        name = "laptop-base";
        description = "Core infra nixpkgs, Home Manager, and NixOS hardware profiles";
        scope = "laptop";
        subflakeInputs."./infra" = [ "nixpkgs" ];
        inputs = [
          "infra"
          "home-manager"
          "nixos-hardware"
        ];
        commitTitle = "chore: update laptop base flake inputs";
        branchPrefix = "automation/flake-update-laptop-base";
      }
    ];
    manualInputs = [
      "disko"
      "impermanence"
      "lanzaboote"
      "sops-nix"
    ];
    subflakeManualInputs."./infra" = [
      "treefmt-nix"
      "oranc"
    ];
  };
}
