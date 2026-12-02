# Isolated development-shell command policies shared across shells and VM scenarios.
{
  inputs,
  pkgs,
  system,
  colmenaPackage ? inputs.colmena.packages.${system}.default,
}:
let
  sandbox = import ./tool-sandbox.nix { inherit pkgs; };
  bwrap = import ./bwrap.nix { inherit pkgs; };
  networkTool =
    name: package:
    sandbox {
      inherit name package;
      network = true;
      writable = [ "tmp/devtools/network" ];
    };
in
{
  nixfmt = bwrap {
    package = pkgs.nixfmt;
    mode = "rw-work";
  };
  ruff = bwrap {
    package = pkgs.ruff;
    mode = "rw-work";
  };
  shellcheck = bwrap {
    package = pkgs.shellcheck;
    name = "shellcheck";
    mode = "ro-host";
  };
  hujsonfmt = bwrap {
    package = pkgs.hujsonfmt;
    mode = "rw-work";
  };
  restic = bwrap {
    package = pkgs.restic;
    mode = "rw-work";
    cacheDirEnv = "RESTIC_CACHE_DIR";
    network = true;
    # Backup lock recovery compares the recorded PID with the host's /proc.
    unsharePid = false;
    passEnvironment = [
      "RESTIC_REPOSITORY"
      "RESTIC_REPOSITORY_FILE"
      "RESTIC_PASSWORD"
      "RESTIC_PASSWORD_FILE"
      "RESTIC_PASSWORD_COMMAND"
      "B2_ACCOUNT_ID"
      "B2_ACCOUNT_KEY"
      "AWS_ACCESS_KEY_ID"
      "AWS_SECRET_ACCESS_KEY"
      "AWS_DEFAULT_REGION"
    ];
  };
  distribution = sandbox {
    name = "registry";
    package = pkgs.distribution;
    network = true;
    writable = [ "tmp/devtools/cache" ];
  };
  openvpn = bwrap {
    package = pkgs.openvpn;
    mode = "scoped";
    network = true;
    roBinds = [
      "$PWD"
      "/tmp"
    ];
    rwBinds = [ "$TMPDIR" ];
  };
  colmena = sandbox {
    name = "colmena";
    package = colmenaPackage;
    network = true;
    nix = true;
    runtime = [
      pkgs.nix
      pkgs.git
      pkgs.openssh
      pkgs.netcat-openbsd
    ];
    roPaths = [
      "/etc/ssh"
      "/run/site-identity"
      "$HOME/.ssh"
      "$PROJECT/tmp/vps"
    ];
    maskedRelPaths = [
      "tmp/vps/secrets"
      "tmp/vps/subscriptions"
    ];
    forwardSshAgent = true;
    passEnvironment = [
      "NIX_CONFIG"
      "SSH_CONFIG_FILE"
    ];
  };
  sing-box = networkTool "sing-box" pkgs.sing-box;
  dnsdist = networkTool "dnsdist" pkgs.dnsdist;
  dnsproxy = networkTool "dnsproxy" pkgs.dnsproxy;
  dns-collector = networkTool "go-dnscollector" pkgs.dns-collector;
  actionlint = sandbox {
    package = pkgs.actionlint;
    runtime = [ pkgs.shellcheck ];
  };
  oranc = sandbox {
    name = "oranc";
    package = inputs.infra.packages.${system}.oranc;
    network = true;
    nix = true;
    extraWritablePaths = [ "/nix/var/nix/db" ];
    runtime = [ pkgs.nix ];
    writable = [ "tmp/devtools/cache" ];
    passEnvironment = [
      "ORANC_USERNAME"
      "ORANC_PASSWORD"
      "ORANC_SIGNING_KEY"
      "NIX_CONFIG"
    ];
  };
}
