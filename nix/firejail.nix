{ pkgs }:
{
  package,
  binaries,
  optionalBinaries ? [ ],
  libexecBinaries ? [ ],
  optionalLibexecBinaries ? [ ],
  profile,
  privateEtc ? true,
  arguments ? [ ],
}:
let
  inherit (pkgs) lib;
  defaultTzDir = "${pkgs.tzdata}/share/zoneinfo";
  realpathBin = "${pkgs.coreutils}/bin/realpath";
  required = map (name: "bin/${name}") binaries ++ map (name: "libexec/${name}") libexecBinaries;
  optional =
    map (name: "bin/${name}") optionalBinaries ++ map (name: "libexec/${name}") optionalLibexecBinaries;
  wrapBinary = path: ''
    rm -- "$out"/${lib.escapeShellArg path}
    cat > "$out"/${lib.escapeShellArg path} <<'WRAPPER'
    #!${pkgs.runtimeShell}
    tz_dir=${lib.escapeShellArg defaultTzDir}
    tz_target=$(${realpathBin} -e /etc/localtime 2>/dev/null || true)
    if [[ -n "''${TZDIR:-}" ]]; then
      resolved_tzdir=$(${realpathBin} -e -- "$TZDIR" 2>/dev/null || true)
      [[ -n "$resolved_tzdir" ]] && tz_dir="$resolved_tzdir"
    elif [[ "$tz_target" == */zoneinfo/* ]]; then
      tz_dir="''${tz_target%%/zoneinfo/*}/zoneinfo"
    fi
    tz_args=(--env="TZDIR=$tz_dir")
    if [[ -n "''${TZ:-}" ]]; then
      tz_args+=(--env="TZ=$TZ")
    ${lib.optionalString privateEtc ''
      elif [[ "$tz_target" == */zoneinfo/* ]]; then
        tz_args+=(--env="TZ=''${tz_target#*/zoneinfo/}")
    ''}fi
    exec /run/wrappers/bin/firejail --quiet "''${tz_args[@]}" --profile=${lib.escapeShellArg "${profile}"} -- ${
      lib.escapeShellArgs ([ "${package}/${path}" ] ++ arguments)
    } "$@"
    WRAPPER
    chmod +x "$out"/${lib.escapeShellArg path}
  '';
in
pkgs.symlinkJoin {
  name = "${pkgs.lib.getName package}-sandboxed";
  pname = pkgs.lib.getName package;
  version = pkgs.lib.getVersion package;
  paths = map (output: pkgs.lib.getOutput output package) (
    package.meta.outputsToInstall or [ "out" ]
  );
  nativeBuildInputs = [ pkgs.python3 ];
  meta = package.meta // {
    priority = -10;
    outputsToInstall = [ "out" ];
  };
  passthru.unwrapped = package;
  postBuild = ''
    ${lib.concatMapStringsSep "\n" wrapBinary required}
    ${lib.concatMapStringsSep "\n" (path: ''
      if [[ -e "$out"/${lib.escapeShellArg path} || -L "$out"/${lib.escapeShellArg path} ]]; then
        ${wrapBinary path}
      fi
    '') optional}
    python3 ${../scripts/desktop/sandbox_desktop.py} "$out" ${package} ${
      lib.escapeShellArgs (required ++ optional)
    }
  '';
}
