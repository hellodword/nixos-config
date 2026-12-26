# Construct consumer outputs.lib.ci contracts with full compile-time input classification.
{
  infra ? null,
}:
let
  fail = message: throw "infra.lib.ci: ${message}";

  sortStrings = builtins.sort builtins.lessThan;

  uniqueStrings =
    list: builtins.foldl' (acc: item: if builtins.elem item acc then acc else acc ++ [ item ]) [ ] list;

  stripDotSlash =
    pathStr:
    if builtins.stringLength pathStr >= 2 && builtins.substring 0 2 pathStr == "./" then
      builtins.substring 2 (builtins.stringLength pathStr - 2) pathStr
    else
      pathStr;

  expectAttrs =
    label: val: if builtins.isAttrs val then val else fail "${label} must be an attribute set";

  expectKnownAttrs =
    label: allowed: val:
    let
      attrs = expectAttrs label val;
      unknown = builtins.filter (attr: !(builtins.elem attr allowed)) (builtins.attrNames attrs);
    in
    if unknown == [ ] then
      attrs
    else
      fail (
        "unknown attributes in ${label}: [${builtins.concatStringsSep ", " unknown}];"
        + " allowed attributes: [${builtins.concatStringsSep ", " allowed}]"
      );

  expectString = label: val: if builtins.isString val then val else fail "${label} must be a string";

  expectNonEmptyString =
    label: val:
    if builtins.isString val && val != "" then val else fail "${label} must be a non-empty string";

  expectBool = label: val: if builtins.isBool val then val else fail "${label} must be a boolean";

  expectList = label: val: if builtins.isList val then val else fail "${label} must be a list";

  expectPositiveInt =
    label: val:
    if builtins.isInt val && val > 0 then val else fail "${label} must be a positive integer";

  expectUniqueNonEmptyStrings =
    label: itemNoun: val:
    let
      list = expectList label val;
    in
    if !(builtins.all (s: builtins.isString s && s != "") list) then
      fail "${label} must be a list of non-empty ${itemNoun} strings"
    else if builtins.length (uniqueStrings list) != builtins.length list then
      fail "${label} contains duplicate ${itemNoun}s"
    else
      list;

  classifyUnit =
    {
      unitLabel,
      inputsAttr,
      lockFile,
      lockfileRel,
    }:
    let
      checkedInputs = expectAttrs "${unitLabel} inputs" inputsAttr;
      declaredInputs = sortStrings (
        builtins.filter (name: name != "self") (builtins.attrNames checkedInputs)
      );
      resolved =
        if lockFile != null && builtins.pathExists lockFile then
          let
            lock = builtins.fromJSON (builtins.readFile lockFile);
            rootInputs = lock.nodes.${lock.root or "root"}.inputs or { };
            lockedNames = sortStrings (builtins.attrNames rootInputs);
            missingFromLock = builtins.filter (name: !(builtins.elem name lockedNames)) declaredInputs;
            extraInLock = builtins.filter (name: !(builtins.elem name declaredInputs)) lockedNames;
            syncOk =
              if lockedNames == declaredInputs then
                true
              else
                fail (
                  "lockfile inputs in ${lockfileRel} do not match declared flake inputs in ${unitLabel}"
                  + " (missing from lockfile: [${builtins.concatStringsSep ", " missingFromLock}];"
                  + " extra in lockfile: [${builtins.concatStringsSep ", " extraInLock}])"
                );
            followedList = builtins.seq syncOk (
              builtins.concatMap (
                name:
                let
                  target = rootInputs.${name};
                in
                if builtins.isList target then
                  [
                    {
                      inherit name;
                      follows = builtins.concatStringsSep "/" target;
                    }
                  ]
                else
                  [ ]
              ) declaredInputs
            );
            followedByName = builtins.listToAttrs (
              map (item: {
                inherit (item) name;
                value = item.follows;
              }) followedList
            );
            directInputs = builtins.filter (name: !(builtins.hasAttr name followedByName)) declaredInputs;
          in
          {
            inherit
              lock
              followedList
              followedByName
              directInputs
              ;
          }
        else
          {
            lock = null;
            followedList = [ ];
            followedByName = { };
            directInputs = declaredInputs;
          };
    in
    {
      inherit unitLabel lockfileRel declaredInputs;
      inherit (resolved)
        lock
        followedList
        followedByName
        directInputs
        ;
    };

  checkSharedInputs =
    root: sub:
    let
      resolve =
        lock: edge:
        if builtins.isList edge then
          builtins.foldl' (node: name: resolve lock node.inputs.${name}) lock.nodes.${lock.root} edge
        else
          lock.nodes.${edge};
      inputsOf = unit: unit.lock.nodes.${unit.lock.root}.inputs;
      rootInputs = inputsOf root;
      infraInputs =
        if rootInputs ? infra then (resolve root.lock rootInputs.infra).inputs or { } else { };
      identity =
        lock: edge:
        let
          inherit (resolve lock edge) locked;
        in
        {
          rev = locked.rev or null;
          narHash = locked.narHash or null;
        };
    in
    if sub == null || root.lock == null || sub.lock == null then
      true
    else
      map (
        name:
        let
          expected = identity sub.lock (inputsOf sub).${name};
          matches = inputs: !(inputs ? ${name}) || identity root.lock inputs.${name} == expected;
        in
        if matches rootInputs && matches infraInputs then
          true
        else
          fail "shared input '${name}' differs between ${root.lockfileRel} and ${sub.lockfileRel} (rev or narHash)"
      ) sub.directInputs;

  checkDirectInput =
    unit: location: inputName:
    if !(builtins.isString inputName && inputName != "") then
      fail "${location} must contain non-empty input name strings"
    else if builtins.hasAttr inputName unit.followedByName then
      fail (
        "${location} cannot include input '${inputName}' in ${unit.unitLabel}:"
        + " '${inputName}' follows '${
           unit.followedByName.${inputName}
         }' and updates automatically with its target"
      )
    else if !(builtins.elem inputName unit.directInputs) then
      fail (
        "${location} references unknown input '${inputName}' in ${unit.unitLabel};"
        + " valid direct inputs: [${builtins.concatStringsSep ", " unit.directInputs}]"
      )
    else
      true;

  validateUnitClassification =
    {
      unit,
      manualLocation,
      entries,
    }:
    let
      perEntryChecks = builtins.concatMap (
        entry:
        map (checkDirectInput unit entry.location) (
          expectList "${entry.location} (input names)" entry.inputs
        )
      ) entries;

      duplicateChecks = map (
        directName:
        let
          occurrences = builtins.concatMap (
            entry: map (_: entry.location) (builtins.filter (candidate: candidate == directName) entry.inputs)
          ) entries;
        in
        if builtins.length occurrences > 1 then
          fail (
            "direct input '${directName}' in ${unit.unitLabel} is classified more than once: "
            + builtins.concatStringsSep ", " occurrences
          )
        else
          true
      ) unit.directInputs;

      unclassified = builtins.filter (
        directName: !(builtins.any (entry: builtins.elem directName entry.inputs) entries)
      ) unit.directInputs;

      completenessCheck =
        if unclassified == [ ] then
          true
        else
          fail (
            "unclassified direct inputs in ${unit.unitLabel}: [${builtins.concatStringsSep ", " unclassified}];"
            + " add each to an update.lanes entry or ${manualLocation}"
          );
    in
    builtins.deepSeq [
      perEntryChecks
      duplicateChecks
      completenessCheck
    ] true;

  mkScope =
    scopeName: validated: scopeSpec:
    let
      inherit (validated)
        meta
        buildName
        driverGroupName
        vmGroups
        ;
      vmEntries = builtins.concatMap (
        group:
        map (name: {
          inherit name;
          value = group.checks.${name};
        }) (builtins.attrNames group.checks)
      ) vmGroups;
      vmChecks = builtins.listToAttrs vmEntries;
      vmNames = map (entry: entry.name) vmEntries;
      drivers = builtins.listToAttrs (
        map (name: {
          name = "${name}-driver";
          value = vmChecks.${name}.driver;
        }) vmNames
      );
      driverJobs = map (name: {
        job = "${name}-driver";
        prepares = name;
      }) vmNames;
      rawJobs = scopeSpec.build // drivers // vmChecks;
      missingExports = builtins.filter (jobName: !(builtins.hasAttr jobName rawJobs)) meta.exportJobs;
      jobs =
        if missingExports == [ ] then
          rawJobs
        else
          fail (
            "scopes.${scopeName}.exportJobs references unknown jobs:"
            + " [${builtins.concatStringsSep ", " missingExports}]"
          );
      mkGroup = name: groupJobs: vm: kvm: maxJobs: {
        inherit
          name
          vm
          kvm
          maxJobs
          ;
        jobs = groupJobs;
      };
    in
    {
      inherit jobs;
      inherit (meta) description system exportJobs;
      groups = [
        (mkGroup buildName (
          builtins.attrNames scopeSpec.build ++ (if meta.driverKvm then [ ] else driverJobs)
        ) null false 1)
      ]
      ++ (
        if meta.driverKvm && driverJobs != [ ] then
          [ (mkGroup driverGroupName driverJobs null true 1) ]
        else
          [ ]
      )
      ++ map (
        group: mkGroup group.name (builtins.attrNames group.checks) "nixos" true (group.maxJobs or 1)
      ) vmGroups;
      cache =
        if meta.cache == null then
          null
        else
          meta.cache
          // {
            mode = "incremental";
            inherit (scopeSpec.cachePolicy)
              excludedPaths
              excludedDerivations
              bundles
              privateBuilds
              ;
          };
    };

  mkProject =
    {
      flake,
      inputs,
      lockFile ? (flake + "/flake.lock"),
      lockfileRel ? "flake.lock",
      subflakes ? { },
      cacheConfig ? null,
      defaultScope ? null,
      scopes,
      update,
    }:
    let
      scopeNames =
        let
          names = sortStrings (builtins.attrNames (expectAttrs "scopes" scopes));
        in
        if names != [ ] then names else fail "scopes must be a non-empty attribute set";

      effectiveDefaultScope =
        let
          chosen =
            if defaultScope != null then
              defaultScope
            else if scopes ? default then
              "default"
            else
              builtins.head scopeNames;
        in
        if builtins.isString chosen && builtins.hasAttr chosen scopes then
          chosen
        else
          fail (
            "defaultScope '${toString chosen}' is not one of the declared scopes"
            + " ([${builtins.concatStringsSep ", " scopeNames}])"
          );

      subflakeNames = sortStrings (builtins.attrNames (expectAttrs "subflakes" subflakes));

      rootUnit = classifyUnit {
        unitLabel = "root flake";
        inputsAttr = inputs;
        inherit lockFile lockfileRel;
      };

      subflakeUnits = builtins.listToAttrs (
        map (
          subKey:
          let
            spec = expectAttrs "subflakes.\"${subKey}\"" subflakes.${subKey};
            hasInputs =
              if spec ? inputs then
                true
              else
                fail "subflakes.\"${subKey}\" must be an attribute set containing 'inputs'";
            relClean = stripDotSlash subKey;
            subLockfileRel = spec.lockfileRel or "${relClean}/flake.lock";
            subLockFile = if spec ? lockFile then spec.lockFile else (flake + "/${subLockfileRel}");
          in
          {
            name = subKey;
            value = builtins.seq hasInputs (classifyUnit {
              unitLabel = "subflake '${subKey}'";
              inputsAttr = spec.inputs;
              lockFile = subLockFile;
              lockfileRel = subLockfileRel;
            });
          }
        ) subflakeNames
      );

      checkedUpdate = expectKnownAttrs "update" [
        "lanes"
        "manualInputs"
        "subflakeManualInputs"
      ] update;

      rawLanes = expectList "update.lanes" (checkedUpdate.lanes or [ ]);
      manualInputs = expectList "update.manualInputs" (checkedUpdate.manualInputs or [ ]);
      rawSubflakeManual = expectAttrs "update.subflakeManualInputs" (
        checkedUpdate.subflakeManualInputs or { }
      );

      checkDeclaredSubflakes =
        location: attrSet:
        let
          undeclared = builtins.filter (subKey: !(builtins.hasAttr subKey subflakeUnits)) (
            builtins.attrNames attrSet
          );
        in
        if undeclared == [ ] then
          true
        else
          fail (
            "${location} references undeclared subflake '${builtins.head undeclared}';"
            + " declared subflakes: [${builtins.concatStringsSep ", " subflakeNames}]"
          );

      manualSubflakesOk = checkDeclaredSubflakes "update.subflakeManualInputs" rawSubflakeManual;

      allowedLaneAttrs = [
        "name"
        "description"
        "scope"
        "inputs"
        "subflakeInputs"
        "ignoreOnlyInputs"
        "commitTitle"
        "branchPrefix"
      ];

      checkUniqueLaneNames = builtins.foldl' (
        seen: rawLane:
        let
          lane = expectAttrs "each entry in update.lanes" rawLane;
          laneName = expectNonEmptyString "update lane 'name'" (lane.name or null);
        in
        if builtins.elem laneName seen then
          fail "duplicate update lane name '${laneName}'"
        else
          seen ++ [ laneName ]
      ) [ ] rawLanes;

      normalizeLane =
        rawLane:
        let
          name = rawLane.name;
          lane = expectKnownAttrs "update lane '${name}'" allowedLaneAttrs rawLane;
          description = expectString "lane '${name}' description" (lane.description or "");
          scope = lane.scope or effectiveDefaultScope;
          scopeOk =
            if builtins.isString scope && builtins.hasAttr scope scopes then
              true
            else
              fail (
                "update lane '${name}' references unknown scope '${toString scope}';"
                + " valid scopes: [${builtins.concatStringsSep ", " scopeNames}]"
              );
          laneInputs = expectList "lane '${name}' inputs" (lane.inputs or [ ]);
          rawSubInputs = expectAttrs "lane '${name}' subflakeInputs" (lane.subflakeInputs or { });
          subflakesOk = checkDeclaredSubflakes "lane '${name}' subflakeInputs" rawSubInputs;
          emptySubKeys = builtins.filter (
            subKey: (expectList "lane '${name}' subflakeInputs.\"${subKey}\"" rawSubInputs.${subKey}) == [ ]
          ) (builtins.attrNames rawSubInputs);
          subflakeInputs = builtins.removeAttrs rawSubInputs emptySubKeys;
          nonEmptySubKeys = sortStrings (builtins.attrNames subflakeInputs);
          ignoreOnlyInputs = expectUniqueNonEmptyStrings "lane '${name}' ignoreOnlyInputs" "input name" (
            lane.ignoreOnlyInputs or [ ]
          );
          ignoreChecks = map (
            ig:
            builtins.seq (checkDirectInput rootUnit "lane '${name}' ignoreOnlyInputs" ig) (
              if builtins.elem ig laneInputs then
                true
              else
                fail (
                  "lane '${name}' ignoreOnlyInputs includes '${ig}',"
                  + " which is not in lane '${name}' inputs ([${builtins.concatStringsSep ", " laneInputs}])"
                )
            )
          ) ignoreOnlyInputs;
          commitTitle = expectNonEmptyString "update lane '${name}' 'commitTitle'" (lane.commitTitle or null);
          branchPrefix = expectNonEmptyString "update lane '${name}' branchPrefix" (
            lane.branchPrefix or "automation/flake-update-${name}"
          );
          targets =
            (map (flake: {
              inherit flake;
              inputs = subflakeInputs.${flake};
            }) nonEmptySubKeys)
            ++ (
              if laneInputs == [ ] then
                [ ]
              else
                [
                  {
                    flake = ".";
                    inputs = laneInputs;
                  }
                ]
            );
          targetsOk =
            if targets != [ ] then
              true
            else
              fail "update lane '${name}' must update at least one root or subflake input";
          allowedLockfiles = uniqueStrings (
            map (
              target:
              if target.flake == "." then rootUnit.lockfileRel else subflakeUnits.${target.flake}.lockfileRel
            ) targets
          );
        in
        builtins.deepSeq
          [
            scopeOk
            subflakesOk
            ignoreChecks
            targetsOk
            commitTitle
            branchPrefix
            allowedLockfiles
          ]
          {
            inherit
              name
              description
              scope
              subflakeInputs
              targets
              allowedLockfiles
              ignoreOnlyInputs
              commitTitle
              branchPrefix
              ;
            inputs = laneInputs;
          };

      normalizedLanes = builtins.seq checkUniqueLaneNames (map normalizeLane rawLanes);

      rootClassificationOk = validateUnitClassification {
        unit = rootUnit;
        manualLocation = "update.manualInputs";
        entries =
          (map (lane: {
            location = "lane '${lane.name}' inputs";
            inherit (lane) inputs;
          }) normalizedLanes)
          ++ [
            {
              location = "update.manualInputs";
              inputs = manualInputs;
            }
          ];
      };

      subflakeClassificationsOk = map (
        subKey:
        validateUnitClassification {
          unit = subflakeUnits.${subKey};
          manualLocation = "update.subflakeManualInputs.\"${subKey}\"";
          entries =
            (map (lane: {
              location = "lane '${lane.name}' subflakeInputs.\"${subKey}\"";
              inputs = lane.subflakeInputs.${subKey} or [ ];
            }) normalizedLanes)
            ++ [
              {
                location = "update.subflakeManualInputs.\"${subKey}\"";
                inputs = rawSubflakeManual.${subKey} or [ ];
              }
            ];
        }
      ) subflakeNames;

      subflakeManualInputs = builtins.mapAttrs (
        subKey: _: rawSubflakeManual.${subKey} or [ ]
      ) subflakeUnits;

      updateContract = {
        rootLockfile = rootUnit.lockfileRel;
        laneOrder = map (lane: lane.name) normalizedLanes;
        lanes = builtins.listToAttrs (
          map (lane: {
            inherit (lane) name;
            value = lane;
          }) normalizedLanes
        );
        lanesList = normalizedLanes;
        inherit manualInputs subflakeManualInputs;
        followedInputs = rootUnit.followedList;
        subflakeFollowedInputs = builtins.mapAttrs (_: unit: unit.followedList) subflakeUnits;
        directInputs = rootUnit.directInputs;
        subflakeDirectInputs = builtins.mapAttrs (_: unit: unit.directInputs) subflakeUnits;
      };

      allowedScopeAttrs = [
        "description"
        "system"
        "buildName"
        "build"
        "vmGroups"
        "driverKvm"
        "driverGroupName"
        "exportJobs"
        "cacheConfig"
        "cacheIdentity"
        "privateCacheIdentity"
        "cachePolicy"
      ];

      allowedVmGroupAttrs = [
        "name"
        "checks"
        "maxJobs"
      ];

      validateScope =
        scopeName: rawSpec:
        let
          scopeSpec = expectKnownAttrs "scopes.${scopeName}" allowedScopeAttrs rawSpec;
          hasBuildOk =
            if builtins.hasAttr "build" scopeSpec then true else fail "scopes.${scopeName} must define 'build'";
          description = expectString "scopes.${scopeName}.description" (scopeSpec.description or "");
          system = expectNonEmptyString "scopes.${scopeName}.system" (scopeSpec.system or "x86_64-linux");
          exportJobs = expectUniqueNonEmptyStrings "scopes.${scopeName}.exportJobs" "job name" (
            scopeSpec.exportJobs or [ ]
          );
          buildName = expectNonEmptyString "scopes.${scopeName}.buildName" (scopeSpec.buildName or "build");
          driverKvm = expectBool "scopes.${scopeName}.driverKvm" (scopeSpec.driverKvm or false);
          driverGroupName = expectNonEmptyString "scopes.${scopeName}.driverGroupName" (
            scopeSpec.driverGroupName or "drivers"
          );
          vmGroups = expectList "scopes.${scopeName}.vmGroups" (scopeSpec.vmGroups or [ ]);
          vmGroupsValidated = builtins.foldl' (
            seen: rawGroup:
            let
              baseGroup = expectAttrs "each entry in scopes.${scopeName}.vmGroups" rawGroup;
              group =
                expectKnownAttrs "scopes.${scopeName}.vmGroups entry '${baseGroup.name or "<unnamed>"}'"
                  allowedVmGroupAttrs
                  baseGroup;
              gName = expectNonEmptyString "scopes.${scopeName}.vmGroups entry 'name'" (group.name or null);
              uniqueOk =
                if builtins.elem gName seen then
                  fail "duplicate vmGroups name '${gName}' in scopes.${scopeName}"
                else
                  true;
              checksOk =
                if builtins.hasAttr "checks" group && builtins.isAttrs group.checks then
                  true
                else
                  fail "scopes.${scopeName}.vmGroups entry '${gName}' must define an attribute set 'checks'";
              maxJobsOk = expectPositiveInt "scopes.${scopeName}.vmGroups entry '${gName}' maxJobs" (
                group.maxJobs or 1
              );
            in
            builtins.deepSeq [ uniqueOk checksOk maxJobsOk ] (seen ++ [ gName ])
          ) [ ] vmGroups;
          vmGroupNames = builtins.seq vmGroupsValidated (map (group: group.name) vmGroups);
          vmGroupChecks = builtins.listToAttrs (
            map (group: {
              inherit (group) name;
              value = builtins.attrNames group.checks;
            }) vmGroups
          );
          hasDrivers = builtins.any (group: builtins.attrNames group.checks != [ ]) vmGroups;
          buildGroups = [ buildName ] ++ (if driverKvm && hasDrivers then [ driverGroupName ] else [ ]);
          sCacheConfig = if scopeSpec ? cacheConfig then scopeSpec.cacheConfig else cacheConfig;
          sIdentity =
            if (scopeSpec.cacheIdentity or null) != null then
              scopeSpec.cacheIdentity
            else if sCacheConfig != null then
              sCacheConfig.target or null
            else
              null;
          privateIdentity = scopeSpec.privateCacheIdentity or sCacheConfig.privateTarget or null;
          private =
            let
              label = "scopes.${scopeName}.privateCacheIdentity";
              registry = expectNonEmptyString "${label}.registry" (privateIdentity.registry or "ghcr.io");
              repository = expectNonEmptyString "${label}.repository" (privateIdentity.repository or null);
              publicKey = expectNonEmptyString "${label}.publicKey" (privateIdentity.publicKey or null);
              proxy = builtins.match "(http://[^/]+)/.*" publicCache.targetUri;
            in
            if registry == publicCache.registry && repository == publicCache.repository then
              fail "scopes.${scopeName} must use distinct public and private cache repositories"
            else
              {
                inherit registry repository publicKey;
                targetUri =
                  if
                    privateIdentity == (sCacheConfig.privateTarget or null)
                    && (sCacheConfig.ci.privateUri or null) != null
                  then
                    sCacheConfig.ci.privateUri
                  else if proxy != null then
                    "${builtins.head proxy}/${registry}/${repository}"
                  else
                    fail "${label} requires a CI proxy URI";
              };
          defaultPrivateUri = sCacheConfig.ci.privateUri or null;
          publicSubstituters = builtins.filter (
            uri: uri != defaultPrivateUri
          ) sCacheConfig.ci.settings.substituters;
          publicCache = {
            registry = sIdentity.registry or "ghcr.io";
            inherit (sIdentity) repository publicKey;
            targetUri = sCacheConfig.ci.uri;
            readSubstituters = publicSubstituters;
            trustedPublicKeys = sCacheConfig.ci.settings.trusted-public-keys;
          };
          cache =
            if sCacheConfig == null || (scopeSpec.cachePolicy or null) == null || sIdentity == null then
              null
            else if privateIdentity == null then
              publicCache
            else
              publicCache
              // {
                inherit private;
                readSubstituters = uniqueStrings (publicCache.readSubstituters ++ [ private.targetUri ]);
                trustedPublicKeys = uniqueStrings (publicCache.trustedPublicKeys ++ [ private.publicKey ]);
              };
          meta =
            builtins.deepSeq
              [
                hasBuildOk
                description
                system
                driverKvm
                exportJobs
                buildGroups
                vmGroupNames
              ]
              {
                name = scopeName;
                inherit
                  description
                  system
                  driverKvm
                  buildGroups
                  vmGroupChecks
                  exportJobs
                  cache
                  ;
                groups = buildGroups ++ vmGroupNames;
                vmGroups = vmGroupNames;
              };
        in
        {
          inherit
            meta
            buildName
            driverGroupName
            vmGroups
            ;
        };

      validatedScopes = builtins.mapAttrs validateScope scopes;
      scopesMetadata = builtins.mapAttrs (_: v: v.meta) validatedScopes;
      scopesFull = builtins.mapAttrs (
        scopeName: scopeSpec: mkScope scopeName validatedScopes.${scopeName} scopeSpec
      ) scopes;

      tools =
        if infra == null then
          null
        else
          builtins.mapAttrs (_: pkgs: {
            inherit (pkgs) oranc ci-tools;
          }) (infra.packages or { });

      schemaCheck = builtins.deepSeq [
        effectiveDefaultScope
        manualSubflakesOk
        rootClassificationOk
        subflakeClassificationsOk
        (checkSharedInputs rootUnit (subflakeUnits."./infra" or null))
        (map (sName: scopesMetadata.${sName}.groups) scopeNames)
      ] true;
      baseContract = {
        schemaVersion = 1;
        defaultScope = effectiveDefaultScope;
        update = updateContract;
      };
    in
    builtins.seq schemaCheck (
      baseContract
      // {
        inherit cacheConfig tools;
        scopes = scopesFull;
        metadata = baseContract // {
          scopes = scopesMetadata;
        };
      }
    );
in
{
  inherit mkProject;
}
