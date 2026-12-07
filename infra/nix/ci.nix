# Construct CI manifests and consumer outputs.lib.ci contracts with full compile-time input classification.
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

  normalizeFollowedHint =
    unitLabel: hint:
    if builtins.isList hint then
      map (
        item:
        if builtins.isString item && item != "" then
          {
            name = item;
            follows = "<followed>";
          }
        else if
          builtins.isAttrs item
          && builtins.isString (item.name or null)
          && item.name != ""
          && builtins.isString (item.follows or null)
          && item.follows != ""
        then
          {
            inherit (item) name follows;
          }
        else
          fail "${unitLabel} followedInputs entries must be non-empty strings or { name, follows } attrsets"
      ) hint
    else if builtins.isAttrs hint then
      map (name: {
        inherit name;
        follows = hint.${name};
      }) (sortStrings (builtins.attrNames hint))
    else
      fail "${unitLabel} followedInputs must be a list or attribute set";

  classifyUnit =
    {
      unitLabel,
      inputsAttr,
      lockFile,
      lockfileRel,
      followedHint ? [ ],
    }:
    let
      _ =
        if builtins.isAttrs inputsAttr then true else fail "${unitLabel} inputs must be an attribute set";
      declaredInputs = sortStrings (
        builtins.filter (name: name != "self") (builtins.attrNames inputsAttr)
      );
      hasLock = lockFile != null && builtins.pathExists lockFile;
      fromLock =
        let
          lock = builtins.fromJSON (builtins.readFile lockFile);
          rootNode = lock.root or "root";
          rootInputs = lock.nodes.${rootNode}.inputs or { };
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
          inherit followedList followedByName directInputs;
        };
      fromHint =
        let
          followedList = normalizeFollowedHint unitLabel followedHint;
          unknownHints = builtins.filter (item: !(builtins.elem item.name declaredInputs)) followedList;
          hintsOk =
            if unknownHints == [ ] then
              true
            else
              fail (
                "${unitLabel} followedInputs references unknown inputs: ["
                + builtins.concatStringsSep ", " (map (item: item.name) unknownHints)
                + "]"
              );
          followedByName = builtins.seq hintsOk (
            builtins.listToAttrs (
              map (item: {
                inherit (item) name;
                value = item.follows;
              }) followedList
            )
          );
          directInputs = builtins.filter (name: !(builtins.hasAttr name followedByName)) declaredInputs;
        in
        {
          inherit followedList followedByName directInputs;
        };
      resolved = if hasLock then fromLock else fromHint;
    in
    builtins.seq _ {
      inherit
        unitLabel
        lockfileRel
        declaredInputs
        ;
      inherit (resolved) followedList followedByName directInputs;
    };

  validateUnitClassification =
    {
      unit,
      manualLocation,
      entries,
    }:
    let
      checkEntryInputs =
        entry:
        let
          _ =
            if builtins.isList entry.inputs then
              true
            else
              fail "${entry.location} must be a list of input names";
        in
        builtins.seq _ (
          map (
            inputName:
            if !(builtins.isString inputName && inputName != "") then
              fail "${entry.location} must contain non-empty input name strings"
            else if builtins.hasAttr inputName unit.followedByName then
              fail (
                "${entry.location} cannot include input '${inputName}' in ${unit.unitLabel}:"
                + " '${inputName}' follows '${
                   unit.followedByName.${inputName}
                 }' and updates automatically with its target"
              )
            else if !(builtins.elem inputName unit.directInputs) then
              fail (
                "${entry.location} references unknown input '${inputName}' in ${unit.unitLabel};"
                + " valid direct inputs: [${builtins.concatStringsSep ", " unit.directInputs}]"
              )
            else
              true
          ) entry.inputs
        );

      perEntryChecks = builtins.concatMap checkEntryInputs entries;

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

  mkManifest =
    {
      buildName ? "build",
      build,
      vmGroups ? [ ],
      driverKvm ? false,
      driverGroupName ? "drivers",
      cacheConfig ? null,
      cacheIdentity ? null,
      cachePolicy ? null,
      update ? null,
    }:
    let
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
      identity =
        if cacheIdentity != null then
          cacheIdentity
        else if cacheConfig != null then
          cacheConfig.target
        else
          null;
    in
    {
      jobs = build // drivers // vmChecks;
      groups = [
        {
          name = buildName;
          jobs = builtins.attrNames build ++ (if driverKvm then [ ] else driverJobs);
          vm = null;
          kvm = false;
          maxJobs = 1;
        }
      ]
      ++ (
        if driverKvm && driverJobs != [ ] then
          [
            {
              name = driverGroupName;
              jobs = driverJobs;
              vm = null;
              kvm = true;
              maxJobs = 1;
            }
          ]
        else
          [ ]
      )
      ++ map (group: {
        inherit (group) name;
        jobs = builtins.attrNames group.checks;
        vm = "nixos";
        kvm = true;
        maxJobs = group.maxJobs or 1;
      }) vmGroups;
      cache =
        if cacheConfig == null || cachePolicy == null || identity == null then
          null
        else
          {
            registry = identity.registry or "ghcr.io";
            inherit (identity) repository publicKey;
            mode = "incremental";
            targetUri = cacheConfig.ci.uri;
            readSubstituters = cacheConfig.ci.settings.substituters;
            trustedPublicKeys = cacheConfig.ci.settings.trusted-public-keys;
            inherit (cachePolicy)
              excludedPaths
              excludedDerivations
              bundles
              privateBuilds
              ;
          };
      inherit update;
    };

  mkCiLib =
    {
      infra ? null,
    }:
    let
      mkProject =
        {
          flake,
          inputs,
          lockFile ? (flake + "/flake.lock"),
          lockfileRel ? "flake.lock",
          followedInputs ? [ ],
          subflakes ? { },
          cacheConfig ? null,
          defaultScope ? null,
          scopes,
          update,
        }:
        let
          scopeNames =
            if builtins.isAttrs scopes && builtins.attrNames scopes != [ ] then
              sortStrings (builtins.attrNames scopes)
            else
              fail "scopes must be a non-empty attribute set";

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

          subflakeNames =
            if builtins.isAttrs subflakes then
              sortStrings (builtins.attrNames subflakes)
            else
              fail "subflakes must be an attribute set";

          rootUnit = classifyUnit {
            unitLabel = "root flake";
            inputsAttr = inputs;
            inherit lockFile lockfileRel;
            followedHint = followedInputs;
          };

          subflakeUnits = builtins.listToAttrs (
            map (
              subKey:
              let
                spec = subflakes.${subKey};
                _ =
                  if builtins.isAttrs spec && spec ? inputs then
                    true
                  else
                    fail "subflakes.\"${subKey}\" must be an attribute set containing 'inputs'";
                relClean = stripDotSlash subKey;
                subLockfileRel = spec.lockfileRel or "${relClean}/flake.lock";
                subLockFile = if spec ? lockFile then spec.lockFile else (flake + "/${subLockfileRel}");
              in
              {
                name = subKey;
                value = builtins.seq _ (classifyUnit {
                  unitLabel = "subflake '${subKey}'";
                  inputsAttr = spec.inputs;
                  lockFile = subLockFile;
                  lockfileRel = subLockfileRel;
                  followedHint = spec.followedInputs or [ ];
                });
              }
            ) subflakeNames
          );

          allowedUpdateAttrs = [
            "lanes"
            "manualInputs"
            "subflakeManualInputs"
          ];
          unknownUpdateAttrs =
            if builtins.isAttrs update then
              builtins.filter (attr: !(builtins.elem attr allowedUpdateAttrs)) (builtins.attrNames update)
            else
              fail "update must be an attribute set";
          updateAttrsOk =
            if unknownUpdateAttrs == [ ] then
              true
            else
              fail (
                "unknown attributes in update: [${builtins.concatStringsSep ", " unknownUpdateAttrs}];"
                + " allowed attributes: [${builtins.concatStringsSep ", " allowedUpdateAttrs}]"
              );

          rawLanes =
            let
              val = update.lanes or [ ];
            in
            if builtins.isList val then val else fail "update.lanes must be a list";

          manualInputs =
            let
              val = update.manualInputs or [ ];
            in
            if builtins.isList val then val else fail "update.manualInputs must be a list";

          rawSubflakeManual =
            let
              val = update.subflakeManualInputs or { };
            in
            if builtins.isAttrs val then val else fail "update.subflakeManualInputs must be an attribute set";

          undeclaredManualSubflakes = builtins.filter (subKey: !(builtins.hasAttr subKey subflakeUnits)) (
            builtins.attrNames rawSubflakeManual
          );

          manualSubflakesOk =
            if undeclaredManualSubflakes == [ ] then
              true
            else
              fail (
                "update.subflakeManualInputs references undeclared subflake"
                + " '${builtins.head undeclaredManualSubflakes}';"
                + " declared subflakes: [${builtins.concatStringsSep ", " subflakeNames}]"
              );

          allowedLaneAttrs = [
            "name"
            "description"
            "scope"
            "inputs"
            "subflakeInputs"
            "ignoreOnlyInputs"
            "allowedLockfiles"
            "commitTitle"
            "branchPrefix"
          ];

          checkUniqueLaneNames = builtins.foldl' (
            seen: lane:
            let
              _ =
                if builtins.isAttrs lane then true else fail "each entry in update.lanes must be an attribute set";
              laneName = lane.name or null;
            in
            builtins.seq _ (
              if !(builtins.isString laneName && laneName != "") then
                fail "every update lane must specify a non-empty string 'name'"
              else if builtins.elem laneName seen then
                fail "duplicate update lane name '${laneName}'"
              else
                seen ++ [ laneName ]
            )
          ) [ ] rawLanes;

          normalizeLane =
            lane:
            let
              name = lane.name;
              unknownLaneAttrs = builtins.filter (attr: !(builtins.elem attr allowedLaneAttrs)) (
                builtins.attrNames lane
              );
              attrsOk =
                if unknownLaneAttrs == [ ] then
                  true
                else
                  fail (
                    "unknown attributes in update lane '${name}':"
                    + " [${builtins.concatStringsSep ", " unknownLaneAttrs}]"
                  );
              description =
                let
                  val = lane.description or "";
                in
                if builtins.isString val then val else fail "lane '${name}' description must be a string";
              scope = lane.scope or effectiveDefaultScope;
              scopeOk =
                if builtins.isString scope && builtins.hasAttr scope scopes then
                  true
                else
                  fail (
                    "update lane '${name}' references unknown scope '${toString scope}';"
                    + " valid scopes: [${builtins.concatStringsSep ", " scopeNames}]"
                  );
              laneInputs =
                let
                  val = lane.inputs or [ ];
                in
                if builtins.isList val then val else fail "lane '${name}' inputs must be a list";
              rawSubInputs =
                let
                  val = lane.subflakeInputs or { };
                in
                if builtins.isAttrs val then val else fail "lane '${name}' subflakeInputs must be an attribute set";
              undeclaredLaneSubflakes = builtins.filter (subKey: !(builtins.hasAttr subKey subflakeUnits)) (
                builtins.attrNames rawSubInputs
              );
              subflakesOk =
                if undeclaredLaneSubflakes == [ ] then
                  true
                else
                  fail (
                    "lane '${name}' subflakeInputs references undeclared subflake"
                    + " '${builtins.head undeclaredLaneSubflakes}';"
                    + " declared subflakes: [${builtins.concatStringsSep ", " subflakeNames}]"
                  );
              nonEmptySubKeys = builtins.filter (
                subKey:
                let
                  ins = rawSubInputs.${subKey};
                in
                if builtins.isList ins then
                  ins != [ ]
                else
                  fail "lane '${name}' subflakeInputs.\"${subKey}\" must be a list"
              ) (sortStrings (builtins.attrNames rawSubInputs));
              subflakeInputs = builtins.listToAttrs (
                map (subKey: {
                  name = subKey;
                  value = rawSubInputs.${subKey};
                }) nonEmptySubKeys
              );
              ignoreOnlyInputs =
                let
                  val = lane.ignoreOnlyInputs or [ ];
                in
                if builtins.isList val then val else fail "lane '${name}' ignoreOnlyInputs must be a list";
              ignoreChecks =
                let
                  perIgnore = map (
                    ig:
                    if !(builtins.isString ig && ig != "") then
                      fail "lane '${name}' ignoreOnlyInputs must contain non-empty input name strings"
                    else if builtins.hasAttr ig rootUnit.followedByName then
                      fail (
                        "lane '${name}' ignoreOnlyInputs cannot include input '${ig}':"
                        + " '${ig}' follows '${rootUnit.followedByName.${ig}}' and updates automatically with its target"
                      )
                    else if !(builtins.elem ig rootUnit.directInputs) then
                      fail (
                        "lane '${name}' ignoreOnlyInputs references unknown input '${ig}' in root flake;"
                        + " valid direct inputs: [${builtins.concatStringsSep ", " rootUnit.directInputs}]"
                      )
                    else if !(builtins.elem ig laneInputs) then
                      fail (
                        "lane '${name}' ignoreOnlyInputs includes '${ig}',"
                        + " which is not in lane '${name}' inputs ([${builtins.concatStringsSep ", " laneInputs}])"
                      )
                    else
                      true
                  ) ignoreOnlyInputs;
                  noDupIgnore =
                    if builtins.length (uniqueStrings ignoreOnlyInputs) == builtins.length ignoreOnlyInputs then
                      true
                    else
                      fail "lane '${name}' ignoreOnlyInputs contains duplicate input names";
                in
                builtins.deepSeq [ perIgnore noDupIgnore ] true;
              commitTitle =
                let
                  val = lane.commitTitle or null;
                in
                if builtins.isString val && val != "" then
                  val
                else
                  fail "update lane '${name}' must specify a non-empty string 'commitTitle'";
              branchPrefix =
                let
                  val = lane.branchPrefix or "automation/flake-update-${name}";
                in
                if builtins.isString val && val != "" then
                  val
                else
                  fail "update lane '${name}' branchPrefix must be a non-empty string";
              targets =
                (map (subKey: {
                  flake = subKey;
                  inputs = subflakeInputs.${subKey};
                }) nonEmptySubKeys)
                ++ (
                  if laneInputs != [ ] then
                    [
                      {
                        flake = ".";
                        inputs = laneInputs;
                      }
                    ]
                  else
                    [ ]
                );
              targetsOk =
                if targets != [ ] then
                  true
                else
                  fail "update lane '${name}' must update at least one root or subflake input";
              allowedLockfiles =
                if (lane.allowedLockfiles or null) != null then
                  let
                    val = lane.allowedLockfiles;
                  in
                  if
                    builtins.isList val && val != [ ] && builtins.all (item: builtins.isString item && item != "") val
                  then
                    uniqueStrings val
                  else
                    fail "lane '${name}' allowedLockfiles must be a non-empty list of non-empty relative path strings"
                else
                  uniqueStrings (
                    map (
                      target:
                      if target.flake == "." then rootUnit.lockfileRel else subflakeUnits.${target.flake}.lockfileRel
                    ) targets
                  );
            in
            builtins.deepSeq
              [
                attrsOk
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

          subflakeManualInputs = builtins.listToAttrs (
            map (subKey: {
              name = subKey;
              value = rawSubflakeManual.${subKey} or [ ];
            }) subflakeNames
          );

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
            "cachePolicy"
          ];

          allowedVmGroupAttrs = [
            "name"
            "checks"
            "maxJobs"
          ];

          validateScopeMeta =
            scopeName: scopeSpec:
            let
              _ =
                if builtins.isAttrs scopeSpec then true else fail "scopes.${scopeName} must be an attribute set";
              unknownScopeAttrs = builtins.filter (attr: !(builtins.elem attr allowedScopeAttrs)) (
                builtins.attrNames scopeSpec
              );
              scopeAttrsOk =
                if unknownScopeAttrs == [ ] then
                  true
                else
                  fail (
                    "unknown attributes in scopes.${scopeName}:"
                    + " [${builtins.concatStringsSep ", " unknownScopeAttrs}];"
                    + " allowed attributes: [${builtins.concatStringsSep ", " allowedScopeAttrs}]"
                  );
              hasBuildOk =
                if builtins.hasAttr "build" scopeSpec then true else fail "scopes.${scopeName} must define 'build'";
              description =
                let
                  val = scopeSpec.description or "";
                in
                if builtins.isString val then val else fail "scopes.${scopeName}.description must be a string";
              system =
                let
                  val = scopeSpec.system or "x86_64-linux";
                in
                if builtins.isString val && val != "" then
                  val
                else
                  fail "scopes.${scopeName}.system must be a non-empty string";
              exportJobs =
                let
                  val = scopeSpec.exportJobs or [ ];
                in
                if builtins.isList val && builtins.all (j: builtins.isString j && j != "") val then
                  if builtins.length (uniqueStrings val) == builtins.length val then
                    val
                  else
                    fail "scopes.${scopeName}.exportJobs contains duplicate job names"
                else
                  fail "scopes.${scopeName}.exportJobs must be a list of non-empty job name strings";
              buildName =
                let
                  val = scopeSpec.buildName or "build";
                in
                if builtins.isString val && val != "" then
                  val
                else
                  fail "scopes.${scopeName}.buildName must be a non-empty string";
              driverKvm =
                let
                  val = scopeSpec.driverKvm or false;
                in
                if builtins.isBool val then val else fail "scopes.${scopeName}.driverKvm must be a boolean";
              driverGroupName =
                let
                  val = scopeSpec.driverGroupName or "drivers";
                in
                if builtins.isString val && val != "" then
                  val
                else
                  fail "scopes.${scopeName}.driverGroupName must be a non-empty string";
              vmGroups =
                let
                  val = scopeSpec.vmGroups or [ ];
                in
                if builtins.isList val then val else fail "scopes.${scopeName}.vmGroups must be a list";
              vmGroupsValidated = builtins.foldl' (
                seen: group:
                let
                  isAttrOk =
                    if builtins.isAttrs group then
                      true
                    else
                      fail "each entry in scopes.${scopeName}.vmGroups must be an attribute set";
                  unknownVmAttrs = builtins.seq isAttrOk (
                    builtins.filter (attr: !(builtins.elem attr allowedVmGroupAttrs)) (builtins.attrNames group)
                  );
                  vmAttrsOk =
                    if unknownVmAttrs == [ ] then
                      true
                    else
                      fail (
                        "unknown attributes in scopes.${scopeName}.vmGroups entry '${group.name or "<unnamed>"}':"
                        + " [${builtins.concatStringsSep ", " unknownVmAttrs}];"
                        + " allowed attributes: [${builtins.concatStringsSep ", " allowedVmGroupAttrs}]"
                      );
                  gName = group.name or null;
                  nameOk =
                    if !(builtins.isString gName && gName != "") then
                      fail "each entry in scopes.${scopeName}.vmGroups must define a non-empty string 'name'"
                    else if builtins.elem gName seen then
                      fail "duplicate vmGroups name '${gName}' in scopes.${scopeName}"
                    else
                      true;
                  checksOk =
                    if builtins.hasAttr "checks" group && builtins.isAttrs group.checks then
                      true
                    else
                      fail "scopes.${scopeName}.vmGroups entry '${gName}' must define an attribute set 'checks'";
                  maxJobsOk =
                    let
                      mj = group.maxJobs or 1;
                    in
                    if builtins.isInt mj && mj > 0 then
                      true
                    else
                      fail "scopes.${scopeName}.vmGroups entry '${gName}' maxJobs must be a positive integer";
                in
                builtins.deepSeq [ vmAttrsOk nameOk checksOk maxJobsOk ] (seen ++ [ gName ])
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
              hasCache = sCacheConfig != null && (scopeSpec.cachePolicy or null) != null && sIdentity != null;
            in
            builtins.deepSeq
              [
                _
                scopeAttrsOk
                hasBuildOk
                description
                system
                exportJobs
                buildGroups
                vmGroupNames
              ]
              {
                name = scopeName;
                inherit
                  description
                  system
                  buildGroups
                  vmGroupChecks
                  exportJobs
                  ;
                groups = buildGroups ++ vmGroupNames;
                vmGroups = vmGroupNames;
                cache =
                  if !hasCache then
                    null
                  else
                    {
                      registry = sIdentity.registry or "ghcr.io";
                      inherit (sIdentity) repository publicKey;
                      targetUri = sCacheConfig.ci.uri;
                      readSubstituters = sCacheConfig.ci.settings.substituters;
                      trustedPublicKeys = sCacheConfig.ci.settings.trusted-public-keys;
                    };
              };

          scopesMetadata = builtins.mapAttrs validateScopeMeta scopes;

          scopesFull = builtins.mapAttrs (
            scopeName: scopeSpec:
            let
              meta = scopesMetadata.${scopeName};
              sCacheConfig = if scopeSpec ? cacheConfig then scopeSpec.cacheConfig else cacheConfig;
              manifest = mkManifest {
                buildName = scopeSpec.buildName or "build";
                inherit (scopeSpec) build;
                vmGroups = scopeSpec.vmGroups or [ ];
                driverKvm = scopeSpec.driverKvm or false;
                driverGroupName = scopeSpec.driverGroupName or "drivers";
                cacheConfig = sCacheConfig;
                cacheIdentity = scopeSpec.cacheIdentity or null;
                cachePolicy = scopeSpec.cachePolicy or null;
                update = null;
              };
              checkedJobs =
                let
                  missingExports = builtins.filter (
                    jobName: !(builtins.hasAttr jobName manifest.jobs)
                  ) meta.exportJobs;
                in
                if missingExports == [ ] then
                  manifest.jobs
                else
                  fail (
                    "scopes.${scopeName}.exportJobs references unknown jobs:"
                    + " [${builtins.concatStringsSep ", " missingExports}]"
                  );
            in
            manifest
            // {
              jobs = checkedJobs;
              inherit (meta) description system exportJobs;
            }
          ) scopes;

          infraRev = if infra != null then (infra.rev or null) else null;

          tools =
            if infra == null then
              null
            else
              (builtins.mapAttrs (_: pkgs: {
                inherit (pkgs) oranc ci-tools;
              }) (infra.packages or { }))
              // {
                inherit infraRev;
              };

          schemaCheck = builtins.deepSeq [
            effectiveDefaultScope
            updateAttrsOk
            manualSubflakesOk
            rootClassificationOk
            subflakeClassificationsOk
            (map (sName: scopesMetadata.${sName}.groups) scopeNames)
          ] true;
        in
        builtins.seq schemaCheck {
          schemaVersion = 1;
          defaultScope = effectiveDefaultScope;
          inherit cacheConfig tools;
          scopes = scopesFull;
          update = updateContract;
          metadata = {
            schemaVersion = 1;
            defaultScope = effectiveDefaultScope;
            scopes = scopesMetadata;
            update = updateContract;
            inherit infraRev;
          };
        };
    in
    {
      inherit mkManifest mkProject;
    };
in
(mkCiLib { })
// {
  __functor = _: args: mkCiLib args;
}
