# Shared signed OCI cache configuration renderer and redistribution policy builder.
let
  basePublic = import ./public-caches.nix;
  coreIdentity = builtins.fromJSON (builtins.readFile ./cache-identity.json);
  nixCacheScript = builtins.path {
    path = ../scripts/nix-cache.sh;
    name = "infra-nix-cache.sh";
  };

  dedupe =
    list: builtins.foldl' (acc: item: if builtins.elem item acc then acc else acc ++ [ item ]) [ ] list;

  formatHost = address: if builtins.match ".*:.*" address != null then "[${address}]" else address;

  normalizeRepo =
    repo:
    {
      registry = "ghcr.io";
    }
    // repo;

  renderClientFragment =
    {
      substituters,
      trustedPublicKeys,
      optionalInclude ? null,
    }:
    ''
      extra-substituters = ${builtins.concatStringsSep " " substituters}
      extra-trusted-public-keys = ${builtins.concatStringsSep " " trustedPublicKeys}
      require-sigs = true
    ''
    + (if optionalInclude != null then "!include ${optionalInclude}\n" else "");

  mkCacheConfig =
    {
      target ? null,
      privateTarget ? null,
      extraRepositories ? [ ],
      listenAddress ? "172.17.0.1",
      ciListenAddress ? "127.0.0.2",
      port ? 37515,
      optionalInclude ? null,
      publicDefaults ? basePublic,
    }:
    let
      normalizedTarget = if target == null then null else normalizeRepo target;
      normalizedPrivateTarget = if privateTarget == null then null else normalizeRepo privateTarget;
      normalizedExtras = map normalizeRepo extraRepositories;
      allRepos =
        normalizedExtras
        ++ builtins.filter (repo: repo != null) [
          normalizedTarget
          normalizedPrivateTarget
        ];

      allTrustedKeys = dedupe (publicDefaults.trusted-public-keys ++ map (repo: repo.publicKey) allRepos);

      publicSettings = {
        substituters = dedupe (
          builtins.filter (
            uri: privateTarget == null || builtins.match "https://.+" uri != null
          ) publicDefaults.substituters
        );
        trusted-public-keys = allTrustedKeys;
        require-sigs = true;
      };

      mkProxyScope =
        addr:
        let
          clientAddr =
            if addr == "0.0.0.0" then
              "127.0.0.1"
            else if addr == "::" then
              "::1"
            else
              addr;
          listen = "${formatHost addr}:${toString port}";
          clientEndpoint = "${formatHost clientAddr}:${toString port}";
          uriFor = repo: "http://${clientEndpoint}/${repo.registry}/${repo.repository}";
          uris = dedupe (map uriFor allRepos);
          uri =
            if normalizedTarget != null then
              uriFor normalizedTarget
            else if normalizedExtras != [ ] then
              uriFor (builtins.head normalizedExtras)
            else
              null;
          substituters = dedupe (publicDefaults.substituters ++ uris);
          settings = {
            inherit substituters;
            trusted-public-keys = allTrustedKeys;
            require-sigs = true;
            fallback = true;
            connect-timeout = 5;
          };
        in
        {
          privateUri = if normalizedPrivateTarget == null then null else uriFor normalizedPrivateTarget;
          inherit
            listen
            uri
            uris
            settings
            ;
          text = renderClientFragment {
            inherit substituters;
            trustedPublicKeys = allTrustedKeys;
          };
        };
    in
    {
      target = normalizedTarget;
      privateTarget = normalizedPrivateTarget;
      extraRepositories = normalizedExtras;
      public = {
        settings = publicSettings;
        text = renderClientFragment {
          substituters = publicSettings.substituters;
          trustedPublicKeys = allTrustedKeys;
          inherit optionalInclude;
        };
      };
      local = mkProxyScope listenAddress;
      ci = mkProxyScope ciListenAddress;
    };

  mkPolicy =
    {
      lib,
      flakeOutPath,
      candidates ? [ ],
      extraRestricted ? [ ],
      extraExcluded ? [ ],
      bundles ? [ ],
    }:
    let
      isRestricted =
        package:
        lib.isDerivation package
        && lib.any (license: !(license.redistributable or true)) (lib.toList (package.meta.license or [ ]));

      unwrap =
        package:
        let
          inner = package.passthru.unwrapped or (package.unwrapped or null);
        in
        lib.optionals (lib.isDerivation package) (
          [ package ]
          ++ lib.optionals (inner != null && lib.isDerivation inner && inner.drvPath != package.drvPath) (
            unwrap inner
          )
        );

      outputsOf = package: map (name: toString package.${name}) (package.outputs or [ "out" ]);

      packagePaths =
        package:
        outputsOf package ++ lib.optional (package ? src && package.src != null) (toString package.src);

      uniqueByDrv =
        pkgsList:
        builtins.foldl' (
          acc: pkg:
          if lib.isDerivation pkg && !(builtins.any (existing: existing.drvPath == pkg.drvPath) acc) then
            acc ++ [ pkg ]
          else
            acc
        ) [ ] pkgsList;

      explicitRestricted = lib.concatMap unwrap extraRestricted;
      explicitRestrictedDrvs = map (package: package.drvPath) explicitRestricted;

      explicitExcluded = lib.concatMap unwrap extraExcluded;
      explicitExcludedDrvs = map (package: package.drvPath) explicitExcluded;

      hasRestrictedLayer =
        package:
        lib.any (layer: isRestricted layer || builtins.elem layer.drvPath explicitRestrictedDrvs) (
          unwrap package
        );

      hasExcludedLayer =
        package: lib.any (layer: builtins.elem layer.drvPath explicitExcludedDrvs) (unwrap package);

      restrictedPackages = uniqueByDrv (
        (lib.concatMap (package: lib.optionals (hasRestrictedLayer package) (unwrap package)) candidates)
        ++ explicitRestricted
      );

      excludedPackages = uniqueByDrv (
        restrictedPackages
        ++ (lib.concatMap (package: lib.optionals (hasExcludedLayer package) (unwrap package)) candidates)
        ++ explicitExcluded
      );
    in
    {
      excludedPaths = lib.unique (
        [ (toString flakeOutPath) ] ++ lib.concatMap packagePaths excludedPackages
      );
      excludedDerivations = lib.unique (map (package: package.drvPath) excludedPackages);
      inherit bundles;
      privateBuilds = map (package: {
        name = lib.getName package;
        drv = package.drvPath;
        outputs = outputsOf package;
      }) restrictedPackages;
    };
in
{
  publicSettings = basePublic // {
    require-sigs = true;
  };
  inherit
    coreIdentity
    mkCacheConfig
    mkPolicy
    nixCacheScript
    ;
}
