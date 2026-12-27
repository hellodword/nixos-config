{ pkgs }:
let
  inherit (pkgs) lib;
  terminfo = import ./terminfo.nix { inherit pkgs; };
  shell = "${pkgs.bash}/bin/bash";
  sandboxPy = ../scripts/devtools/sandbox.py;
  nsswitch = pkgs.writeText "bwrap-nsswitch.conf" "passwd: files\ngroup: files\nhosts: files dns\n";
  emptyFile = pkgs.writeText "bwrap-empty-network-file" "";
  protocolXml = "${pkgs.wayland-protocols}/share/wayland-protocols/staging/security-context/security-context-v1.xml";
  bwrapExec =
    pkgs.runCommandCC "bwrap-exec"
      {
        nativeBuildInputs = [ pkgs.buildPackages.wayland-scanner ];
        buildInputs = [
          pkgs.wayland
          pkgs.libseccomp
        ];
      }
      ''
        wayland-scanner client-header ${protocolXml} security-context-v1-client-protocol.h
        wayland-scanner private-code ${protocolXml} security-context-v1-protocol.c
        "$CC" -std=c11 -O2 -Wall -Wextra -Werror -I. \
          ${../scripts/devtools/bwrap-exec.c} security-context-v1-protocol.c \
          -lwayland-client -lseccomp -o "$out"
      '';
  immodulesCache =
    pkgs.runCommand "gtk3-fcitx5-immodules.cache"
      {
        preferLocalBuild = true;
        allowSubstitutes = false;
        nativeBuildInputs = [ (lib.getDev pkgs.buildPackages.gtk3) ];
        disallowedReferences = map lib.getDev [
          pkgs.gtk3
          pkgs.buildPackages.gtk3
        ];
      }
      ''
        GTK_PATH=${pkgs.fcitx5-gtk}/lib/gtk-3.0 gtk-query-immodules-3.0 > "$out"
        grep -q '^"fcitx" ' "$out"
      '';
  words = lib.splitString " ";
  bwrapDefaults =
    lib.genAttrs (words "network audioSocket usbDevices gpuDevices waylandSocket xwayland") (_: false)
    // lib.genAttrs (words "disableUserns unsharePid dieWithParent") (_: true)
    // lib.genAttrs (words "dbus cacheDirEnv _closure") (_: null)
    //
      lib.genAttrs
        (words "extraArgs runtime storePaths roBinds rwBinds roFileArgsUnder passEnvironment secretEnvironment")
        (_: [ ])
    // {
      mode = "hermetic";
      instanceId = "";
      extraEnvironment = { };
    };
  allowedBwrapKeys = builtins.attrNames bwrapDefaults ++ words "package name executable appId";

  mkBwrap =
    rawOpts:
    let
      package = rawOpts.package;
      name = rawOpts.name or (lib.getName package);
      opts =
        bwrapDefaults
        // {
          inherit name;
          executable = name;
          appId = name;
        }
        // rawOpts;
      waylandEnabled = opts.waylandSocket || opts.xwayland;
      hasRel = lib.hasInfix "/" opts.executable;
      destination = if hasRel then "/${opts.executable}" else "/bin/${name}";
      command = if hasRel then "${package}/${opts.executable}" else "${package}/bin/${opts.executable}";
      packages = [
        package
        pkgs.bash
        pkgs.coreutils
      ]
      ++ opts.runtime;
      closure =
        if opts._closure != null then
          opts._closure
        else
          pkgs.closureInfo {
            rootPaths =
              packages
              ++ opts.storePaths
              ++ [ terminfo ]
              ++ lib.optional opts.network pkgs.cacert
              ++ lib.optional opts.unsharePid pkgs.tini
              ++ lib.optional opts.gpuDevices pkgs.mesa
              ++ lib.optionals opts.xwayland [
                pkgs.xwayland-satellite
                pkgs.fcitx5-gtk
                immodulesCache
                pkgs.python3
                sandboxPy
              ];
          };
      namespaces =
        if opts.unsharePid then
          [
            "--unshare-all"
            "--as-pid-1"
          ]
          ++ lib.optional opts.network "--share-net"
        else
          (lib.splitString " " "--unshare-ipc --unshare-uts --unshare-cgroup")
          ++ lib.optional (!opts.network) "--unshare-net";
      variables =
        (lib.splitString " " "TERM COLORTERM NO_COLOR")
        ++ opts.passEnvironment
        ++ lib.optional (opts.cacheDirEnv != null) opts.cacheDirEnv;
      fastHermetic =
        opts.mode == "hermetic"
        && !waylandEnabled
        && opts.dbus == null
        && !opts.audioSocket
        && !opts.usbDevices
        && !opts.gpuDevices;
      execOpts = lib.escapeShellArgs (
        lib.optional (!opts.disableUserns) "--allow-userns"
        ++ lib.concatMap (k: [
          "--secret-env"
          k
        ]) opts.secretEnvironment
      );
      envArgs = lib.escapeShellArgs (
        lib.concatLists (
          lib.mapAttrsToList (k: v: [
            "--setenv"
            k
            v
          ]) opts.extraEnvironment
        )
      );
      fastHead = lib.escapeShellArgs (
        lib.optional opts.dieWithParent "--die-with-parent"
        ++ namespaces
        ++ [ "--unshare-user" ]
        ++ lib.optional opts.disableUserns "--disable-userns"
        ++ (lib.splitString " " "--cap-drop ALL --clearenv --new-session --tmpfs / --proc /proc --dev /dev --dir /nix/store --perms 01777 --tmpfs /tmp")
      );
      fastCmd = lib.escapeShellArgs (
        lib.optionals opts.unsharePid (lib.splitString " " "${pkgs.tini}/bin/tini -g --")
        ++ [ command ]
        ++ opts.extraArgs
      );
      policy = pkgs.writeText "${name}-bwrap.json" (
        builtins.toJSON (
          removeAttrs opts (
            lib.splitString " " "package executable runtime storePaths waylandSocket passEnvironment _closure"
          )
          // {
            kind = "bwrap";
            inherit
              waylandEnabled
              variables
              command
              shell
              ;
            closure = "${closure}/store-paths";
            path = lib.makeBinPath packages;
            terminfo = "${terminfo}/share/terminfo";
            nsswitch = "${nsswitch}";
            emptyFile = "${emptyFile}";
            tini = "${pkgs.tini}/bin/tini";
            python = "${pkgs.python3}/bin/python3";
            ca = if opts.network then "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt" else "";
            dbusProxy = if opts.dbus != null then "${pkgs.xdg-dbus-proxy}/bin/xdg-dbus-proxy" else "";
            xwaylandSatellite =
              if opts.xwayland then "${pkgs.xwayland-satellite}/bin/xwayland-satellite" else "";
            immodulesCache = if opts.xwayland then "${immodulesCache}" else "";
          }
        )
      );
    in
    assert
      lib.all (k: lib.elem k allowedBwrapKeys) (builtins.attrNames rawOpts)
      && lib.elem opts.mode (lib.splitString " " "hermetic ro-full ro-host rw-work scoped")
      && (
        opts.mode != "ro-full"
        || (
          opts.disableUserns
          && !opts.network
          && !opts.audioSocket
          && !opts.usbDevices
          && !opts.gpuDevices
          && !waylandEnabled
          && opts.dbus == null
        )
      )
      && (opts.roFileArgsUnder == [ ] || opts.mode == "scoped")
      && builtins.isList opts.roFileArgsUnder
      && lib.all (p: builtins.isString p && p != "" && p != "/") opts.roFileArgsUnder
      && (opts.cacheDirEnv == null || opts.mode == "rw-work")
      && opts.appId != ""
      && (
        opts.dbus == null
        || (
          builtins.isAttrs opts.dbus
          && lib.all (
            k: lib.elem k (lib.splitString " " "see talk own call broadcast portal log sloppyNames")
          ) (builtins.attrNames opts.dbus)
        )
      )
      && lib.all (k: builtins.match "[a-zA-Z_][a-zA-Z0-9_]*" k != null) (
        variables ++ opts.secretEnvironment ++ builtins.attrNames opts.extraEnvironment
      )
      && lib.intersectLists variables opts.secretEnvironment == [ ]
      && !(lib.any (k: opts.extraEnvironment ? ${k}) opts.secretEnvironment);
    (pkgs.writeTextFile {
      inherit name destination;
      meta.mainProgram = name;
      executable = true;
      text =
        if fastHermetic then
          ''
            #!${pkgs.runtimeShell} -p
            set -euo pipefail
            export PATH=${pkgs.coreutils}/bin
            forwarded=()
            for key in ${lib.escapeShellArgs variables}; do [[ -v $key ]] && forwarded+=(--setenv "$key" "''${!key}"); done
            cwd=$(pwd -P); home=$(realpath -m -- "''${HOME:?}")
            args=(${fastHead})
            while IFS= read -r path; do args+=(--ro-bind "$path" "$path"); done < ${closure}/store-paths
            gid=$(id -g); user=$(id -un) || user=user; group=$(id -gn) || group=group
            exec 3<<<"$user:x:$UID:$gid::$home:/bin/sh"; exec 4<<<"$group:x:$gid:"
            args+=(--symlink ${shell} /bin/sh --symlink ${shell} /bin/bash --ro-bind-data 3 /etc/passwd --ro-bind-data 4 /etc/group
                   --ro-bind ${nsswitch} /etc/nsswitch.conf --dir "$home" --dir "$cwd" --chdir "$cwd"
                   --setenv HOME "$home" --setenv PWD "$cwd" --setenv LANG C.UTF-8 --setenv PATH ${lib.makeBinPath packages}
                   --setenv TMPDIR /tmp --setenv TERMINFO_DIRS ${terminfo}/share/terminfo)
            ${lib.optionalString opts.network ''
              for p in /etc/resolv.conf /etc/hosts; do s=$p; [[ -e $s ]] || s=${emptyFile}; args+=(--ro-bind "$s" "$p"); done
              args+=(--ro-bind ${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt /etc/ssl/certs/ca-certificates.crt --setenv SSL_CERT_FILE /etc/ssl/certs/ca-certificates.crt)
            ''}
            # shellcheck disable=SC2016
            args+=("''${forwarded[@]}" ${envArgs})
            exec ${bwrapExec}${
              lib.optionalString (execOpts != "") " ${execOpts}"
            } ${pkgs.bubblewrap}/bin/bwrap "''${args[@]}" --remount-ro / -- ${fastCmd} "$@"
          ''
        else
          ''
            #!${pkgs.runtimeShell}
            exec ${pkgs.python3}/bin/python3 ${sandboxPy} ${policy} ${bwrapExec} ${pkgs.bubblewrap}/bin/bwrap "$@"
          '';
    }).overrideAttrs
      (old: {
        passthru = (old.passthru or { }) // {
          unwrapped = package;
          inherit closure policy;
        };
      });

  wrapDesktop =
    {
      package,
      binaries ? [ (lib.getName package) ],
      optionalBinaries ? [ ],
      libexecBinaries ? [ ],
      optionalLibexecBinaries ? [ ],
      binaryOverrides ? { },
      desktopRewrites ? true,
      localtime ? (args.mode or "scoped") == "scoped",
      ...
    }@args:
    let
      rawBaseOpts = removeAttrs args (
        lib.splitString " " "package binaries optionalBinaries libexecBinaries optionalLibexecBinaries binaryOverrides desktopRewrites localtime"
      );
      baseMode = rawBaseOpts.mode or "scoped";
      rawPass = rawBaseOpts.passEnvironment or [ ];
      rawSecret = rawBaseOpts.secretEnvironment or [ ];
      rawExtra = rawBaseOpts.extraEnvironment or { };
      baseOpts =
        rawBaseOpts
        // {
          mode = baseMode;
          storePaths = (rawBaseOpts.storePaths or [ ]) ++ lib.optional localtime pkgs.tzdata;
          passEnvironment =
            rawPass
            ++ lib.optional (localtime && !(lib.elem "TZ" (rawPass ++ rawSecret)) && !(rawExtra ? TZ)) "TZ";
          extraEnvironment =
            lib.optionalAttrs (localtime && !(lib.elem "TZDIR" (rawPass ++ rawSecret))) {
              TZDIR = "${pkgs.tzdata}/share/zoneinfo";
            }
            // rawExtra;
        }
        // lib.optionalAttrs (baseMode == "scoped") {
          roBinds = (rawBaseOpts.roBinds or [ ]) ++ lib.optional localtime "/etc/localtime";
        };
      baseClosure = (mkBwrap (baseOpts // { inherit package; })).passthru.closure;
      closureKeys = lib.splitString " " "runtime storePaths network unsharePid gpuDevices xwayland";
      wrapperFor =
        relPath:
        let
          baseName = baseNameOf relPath;
          override = binaryOverrides.${relPath} or binaryOverrides.${baseName} or { };
        in
        mkBwrap (
          baseOpts
          // {
            inherit package;
            name = baseName;
            executable = relPath;
          }
          // lib.optionalAttrs (!(lib.any (k: override ? ${k}) closureKeys)) { _closure = baseClosure; }
          // override
        );
      required = map (n: "bin/${n}") binaries ++ map (n: "libexec/${n}") libexecBinaries;
      optional = map (n: "bin/${n}") optionalBinaries ++ map (n: "libexec/${n}") optionalLibexecBinaries;
      installWrapper = r: ''
        rm -f -- "$out"/${lib.escapeShellArg r}
        install -Dm755 ${wrapperFor r}/${lib.escapeShellArg r} "$out"/${lib.escapeShellArg r}
      '';
    in
    pkgs.symlinkJoin {
      name = "${lib.getName package}-sandboxed";
      pname = lib.getName package;
      version = lib.getVersion package;
      paths = map (o: lib.getOutput o package) (package.meta.outputsToInstall or [ "out" ]);
      nativeBuildInputs = lib.optional desktopRewrites pkgs.python3;
      meta = package.meta // {
        priority = -10;
        outputsToInstall = [ "out" ];
      };
      passthru = (package.passthru or { }) // {
        unwrapped = package;
      };
      postBuild = ''
        ${lib.concatMapStringsSep "\n" installWrapper required}
        ${lib.concatMapStringsSep "\n" (r: ''
          if [[ -e "$out"/${lib.escapeShellArg r} || -L "$out"/${lib.escapeShellArg r} ]]; then ${installWrapper r} fi
        '') optional}
        ${lib.optionalString desktopRewrites ''
          python3 ${../scripts/desktop/sandbox_desktop.py} "$out" ${package} ${
            lib.escapeShellArgs (required ++ optional)
          }
        ''}
      '';
    };
in
{
  __functor = _: mkBwrap;
  inherit wrapDesktop bwrapExec immodulesCache;
}
