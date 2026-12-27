# Three local Nix cache services have independent roles.
# 1. oranc (127.0.0.1:37515) translates HEAD/GET requests into ghcr.io OCI pulls.
#    It also exposes PUT routes, so it stays on host loopback, off all bridges.
# 2. harmonia (172.17.0.1:37516?trusted=1&priority=20) gives containers a
#    zero-copy, read-only export of the host /nix/store. It is never an ncps upstream.
# 3. ncps (172.17.0.1:37517?priority=30, without trusted=1) proxies public HTTPS
#    caches and four oranc endpoints for nixos-config-cache, nixos-config-cache-private,
#    devcontainers-nix-cache and devcontainers-nix-cache-private. Containers upload
#    one store path at a time to /upload with a devcontainer-local-1 signature.
let
  cacheLib = import ../infra/nix/cache.nix;
  bridgeAddress = "172.17.0.1";
  identity = cacheLib.coreIdentity;
  privateIdentity = identity // {
    repository = "${identity.repository}-private";
  };
  devcontainersIdentity = {
    registry = "ghcr.io";
    repository = "hellodword/devcontainers-nix-cache";
    publicKey = "devcontainers-nix-1:Ypa0RlvJA7bRD/K3rdZLyiNMSt4AEgxACAUIrJZ5KD4=";
  };
  devcontainersPrivateIdentity = devcontainersIdentity // {
    repository = "${devcontainersIdentity.repository}-private";
  };
  project = identity // {
    privateRepository = privateIdentity.repository;
    listenAddress = "127.0.0.1";
    port = 37515;
  };
  hostStore = {
    listenAddress = bridgeAddress;
    port = 37516;
    priority = 20;
    uri = "http://${bridgeAddress}:37516";
  };
  sharedCache = {
    listenAddress = bridgeAddress;
    port = 37517;
    priority = 30;
    uri = "http://${bridgeAddress}:37517";
    publicKey = "devcontainer-local-1:cP1TJPpuDIjAYGrunwVLYaIlOuWina/0PQcMhzzHrdo=";
    uploadKeyFile = "/persist/etc/nix/devcontainer-cache.sec";
    upstream =
      let
        settings =
          (cacheLib.mkCacheConfig {
            inherit (project) listenAddress port;
            publicDefaults = cacheLib.publicSettings;
            extraRepositories = [
              identity
              privateIdentity
              devcontainersIdentity
              devcontainersPrivateIdentity
            ];
          }).local.settings;
      in
      {
        urls = settings.substituters;
        publicKeys = settings.trusted-public-keys;
      };
  };
  withProject =
    {
      repository,
      privateRepository ? null,
      publicKey,
      listenAddress ? "127.0.0.1",
      port ? 37515,
      registry ? "ghcr.io",
      extraRepositories ? [ ],
      publicDefaults ? cacheLib.publicSettings,
      ...
    }:
    (cacheLib.mkCacheConfig {
      target = {
        inherit registry repository publicKey;
      };
      privateTarget =
        if privateRepository == null then
          null
        else
          {
            inherit registry publicKey;
            repository = privateRepository;
          };
      inherit
        extraRepositories
        listenAddress
        port
        publicDefaults
        ;
    }).local;
  configured = cacheLib.mkCacheConfig {
    target = identity;
    privateTarget = privateIdentity;
    listenAddress = project.listenAddress;
    ciListenAddress = "127.0.0.2";
    port = project.port;
  };
in
{
  inherit
    bridgeAddress
    configured
    devcontainersIdentity
    devcontainersPrivateIdentity
    hostStore
    privateIdentity
    project
    sharedCache
    withProject
    ;
  publicSettings = cacheLib.publicSettings;
  inherit (configured)
    public
    local
    ci
    target
    privateTarget
    extraRepositories
    ;
}
