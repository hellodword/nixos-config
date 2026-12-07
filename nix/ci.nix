# Declarative outputs.lib.ci contract for laptop and remote scopes and multi-lane updates.
{
  self,
  inputs,
  system ? "x86_64-linux",
}:
let
  inherit (inputs.nixpkgs) lib;
  inherit (inputs.infra.lib.ci) mkProject;
  cacheConfig = import ./cache-config.nix;
  cacheIdentity = inputs.infra.lib.cache.coreIdentity;
  checks = self.checks.${system};

  laptopVMGroups = [
    {
      name = "vm-network-backup";
      names = [
        "vm-network"
        "vm-backup"
        "vm-files"
      ];
    }
    {
      name = "vm-desktop";
      names = [ "vm-desktop" ];
    }
    {
      name = "vm-applications";
      names = [ "vm-applications" ];
    }
  ];

  allVMs = (lib.concatMap (group: group.names) laptopVMGroups) ++ [ "vm-vps" ];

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
in
mkProject {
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
      build =
        sharedProducts
        // {
          inherit (checks) lint;
          system = self.nixosConfigurations.laptop2.config.system.build.toplevel;
          dev-shell = self.devShells.${system}.laptop;
        }
        // lib.genAttrs laptopCheckNames (name: checks.${name});
      vmGroups = map (group: {
        inherit (group) name;
        maxJobs = 1;
        checks = lib.genAttrs group.names (name: checks.${name});
      }) laptopVMGroups;
      cachePolicy = import ./cache-policy.nix {
        flake = self;
        hostName = "laptop2";
        scope = "laptop";
      };
    };

    remote = {
      description = "VPS bootstrap images, Colmena deployment environment, protocol checks, and VPS deployment VM suite";
      inherit system cacheIdentity;
      buildName = "dependencies";
      driverKvm = true;
      driverGroupName = "vm-vps-driver";
      build = sharedProducts // {
        dev-shell = self.devShells.${system}.vps;
        inherit (self.packages.${system}) wrangler;
        inherit (checks) vps;
      };
      vmGroups = [
        {
          name = "vm-vps";
          maxJobs = 1;
          checks = {
            inherit (checks) vm-vps;
          };
        }
      ];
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
