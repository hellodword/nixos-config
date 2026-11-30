{ pkgs }:
{
  package,
  binaries,
  optionalBinaries ? [ ],
  profile,
  arguments ? [ ],
}:
let
  defaultTzDir = "${pkgs.tzdata}/share/zoneinfo";
  realpathBin = "${pkgs.coreutils}/bin/realpath";
  wrapBinary = binary: ''
    rm "$out/bin/${binary}"
    {
      printf '%s\n' \
        '#!${pkgs.runtimeShell}' \
        'tz_dir=${pkgs.lib.escapeShellArg defaultTzDir}' \
        'tz_target=$(${realpathBin} -e /etc/localtime 2>/dev/null || true)' \
        'if [[ -n "''${TZDIR:-}" ]]; then' \
        '  resolved_tzdir=$(${realpathBin} -e -- "$TZDIR" 2>/dev/null || true)' \
        '  [[ -n "$resolved_tzdir" ]] && tz_dir="$resolved_tzdir"' \
        'elif [[ "$tz_target" == */zoneinfo/* ]]; then' \
        '  tz_dir="''${tz_target%%/zoneinfo/*}/zoneinfo"' \
        'fi' \
        'tz_args=(--env="TZDIR=$tz_dir")' \
        'if [[ -n "''${TZ:-}" ]]; then' \
        '  tz_args+=(--env="TZ=$TZ")'
      if [[ "$private_etc" == 1 ]]; then
        printf '%s\n' \
          'elif [[ "$tz_target" == */zoneinfo/* ]]; then' \
          '  tz_args+=(--env="TZ=''${tz_target#*/zoneinfo/}")'
      fi
      printf '%s\n' \
        'fi' \
        'exec /run/wrappers/bin/firejail --quiet "''${tz_args[@]}" --profile=${profile} -- ${package}/bin/${binary} ${pkgs.lib.escapeShellArgs arguments} "$@"'
    } > "$out/bin/${binary}"
    chmod +x "$out/bin/${binary}"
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
    private_etc=$(python3 - ${pkgs.lib.escapeShellArg "${profile}"} ${pkgs.lib.escapeShellArg "${pkgs.firejail}/etc/firejail"} <<'PY'
    from pathlib import Path
    import sys

    etc_dir = Path(sys.argv[2])
    seen = set()
    has_private_etc = False
    ignored_private_etc = False

    def visit(path: Path) -> None:
        global has_private_etc, ignored_private_etc
        if path in seen or not path.is_file():
            return
        seen.add(path)
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if parts[0] == "ignore" and len(parts) >= 2 and parts[1] == "private-etc":
                ignored_private_etc = True
            elif parts[0] == "private-etc" and not ignored_private_etc:
                has_private_etc = True
            elif parts[0] == "include" and len(parts) >= 2:
                inc = Path(parts[1])
                visit(inc if inc.is_absolute() else etc_dir / inc)

    visit(Path(sys.argv[1]))
    print("1" if has_private_etc and not ignored_private_etc else "0")
    PY
    )
    ${pkgs.lib.concatMapStringsSep "\n" wrapBinary binaries}
    ${pkgs.lib.concatMapStringsSep "\n" (binary: ''
      if [[ -e "$out/bin/${binary}" || -L "$out/bin/${binary}" ]]; then
        ${wrapBinary binary}
      fi
    '') optionalBinaries}
    python3 ${../scripts/desktop/sandbox_desktop.py} "$out" ${package} ${
      pkgs.lib.escapeShellArgs (binaries ++ optionalBinaries)
    }
  '';
}
