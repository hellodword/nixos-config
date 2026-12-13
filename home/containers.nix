# Host container launchers and isolated third-party CLI wrappers.
# Untrusted third-party binaries and network/parsing utilities below run inside
# Docker containers (using gVisor runsc except host-networked mitm and NET_ADMIN
# wg-serve) rather than executing directly on the host.
{
  pkgs,
  lib ? pkgs.lib,
  nixosConfig ? { },
}:
let
  formatEndpointHost = addr: if lib.hasInfix ":" addr then "[${addr}]" else addr;
  rawBip = nixosConfig.virtualisation.docker.daemon.settings.bip or "172.17.0.1/16";
  bridgeIp = lib.head (lib.splitString "/" rawBip);
  resolveBridgeAddr =
    addr:
    if
      lib.elem addr [
        "127.0.0.1"
        "::1"
      ]
    then
      null
    else if
      lib.elem addr [
        "0.0.0.0"
        "::"
      ]
    then
      bridgeIp
    else
      addr;

  siteCache = nixosConfig.site.cache or { };
  localCacheHost =
    if (siteCache.enable or false) then
      resolveBridgeAddr (siteCache.listenAddress or "127.0.0.1")
    else
      null;
  localCacheEndpoint =
    if localCacheHost != null then
      "${formatEndpointHost localCacheHost}:${toString (siteCache.port or 37515)}"
    else
      "";

  siteContainers = nixosConfig.site.containers or { };
  hostStoreCfg = siteContainers.hostStoreCache or { };
  hostStoreHost =
    if (siteContainers.enable or false) && (hostStoreCfg.enable or false) then
      resolveBridgeAddr (hostStoreCfg.listenAddress or "172.17.0.1")
    else
      null;
  hostStoreEndpoint =
    if hostStoreHost != null then
      "${formatEndpointHost hostStoreHost}:${toString (hostStoreCfg.port or 37516)}"
    else
      "";

  devcBin = pkgs.writeShellApplication {
    name = "devc";
    runtimeInputs = with pkgs; [
      coreutils
      docker
      jq
      python3
    ];
    runtimeEnv = {
      DEVC_LOCAL_CACHE_ADDR = localCacheEndpoint;
      DEVC_HOST_STORE_CACHE_ADDR = hostStoreEndpoint;
      DEVC_CACHE_LAYOUT = "${../scripts/containers/cache_layout.py}";
    };
    text = builtins.readFile ../scripts/containers/devc.sh;
  };

  devcSuite = pkgs.runCommand "devc-suite" { } ''
    mkdir -p "$out/bin" "$out/share/bash-completion/completions"
    ln -s ${devcBin}/bin/devc "$out/bin/devc"
    ln -s ${../scripts/containers/devc.sh} "$out/share/bash-completion/completions/devc"
  '';

  portForwardBin = pkgs.writeShellApplication {
    name = "docker-port-forward";
    runtimeInputs = with pkgs; [
      docker
      python3
    ];
    text = ''
      exec python3 -I ${../scripts/containers/port_forward.py} "$@"
    '';
  };

  portForwardSuite =
    pkgs.runCommand "docker-port-forward"
      {
        nativeBuildInputs = [ pkgs.shellcheck ];
      }
      ''
        mkdir -p "$out/bin" "$out/share/bash-completion/completions"
        ln -s ${portForwardBin}/bin/docker-port-forward "$out/bin/docker-port-forward"

        cat > "$out/share/bash-completion/completions/docker-port-forward" <<'EOF'
        _docker_port_forward_complete() {
          local cur="''${COMP_WORDS[COMP_CWORD]}"
          local prev=""
          if ((COMP_CWORD > 0)); then
            prev="''${COMP_WORDS[COMP_CWORD - 1]}"
          fi
          if [[ "$prev" == "--forward" ]]; then
            mapfile -t COMPREPLY < <(compgen -W "$(docker ps --format '{{.Names}}' 2>/dev/null)" -- "$cur")
            return 0
          fi
          if [[ "$cur" == -* ]]; then
            mapfile -t COMPREPLY < <(compgen -W "--forward --help -h" -- "$cur")
            return 0
          fi
        }
        complete -F _docker_port_forward_complete docker-port-forward
        EOF
        shellcheck --shell=bash "$out/share/bash-completion/completions/docker-port-forward"
      '';
in
[
  devcSuite
  portForwardSuite
  (pkgs.writeShellApplication {
    name = "apkid";
    runtimeInputs = with pkgs; [
      coreutils
      docker
    ];
    text = ''
      if (($# == 0)); then
        exec docker run --rm --init --cap-drop=ALL --security-opt=no-new-privileges:true \
          --network=none --runtime=runsc -i ghcr.io/hellodword/apkid --help
      fi
      for arg in "$@"; do
        case "$arg" in
          -h | --help | --version)
            exec docker run --rm --init --cap-drop=ALL --security-opt=no-new-privileges:true \
              --network=none --runtime=runsc -i ghcr.io/hellodword/apkid "$@"
            ;;
        esac
      done

      args=("$@")
      target_index=-1
      for ((i = ''${#args[@]} - 1; i >= 0; i--)); do
        if [[ "''${args[i]}" != -* && -e "''${args[i]}" ]]; then
          target_index=$i
          break
        fi
      done
      if ((target_index < 0)); then
        echo "apkid: target file does not exist" >&2
        exit 2
      fi

      target_path="$(realpath -e -- "''${args[target_index]}")"
      input_file="$(basename "$target_path")"
      args[target_index]="/input/$input_file"

      exec docker run --rm --init --cap-drop=ALL --security-opt=no-new-privileges:true \
        --network=none --runtime=runsc -i \
        --volume "$target_path:/input/$input_file:ro" \
        ghcr.io/hellodword/apkid "''${args[@]}"
    '';
  })
  (pkgs.writeShellApplication {
    name = "honor-downloader";
    runtimeInputs = with pkgs; [
      coreutils
      docker
    ];
    text = ''
      mkdir -p "$HOME/Downloads/honor-downloader"
      exec docker run --rm --init --cap-drop=ALL --security-opt=no-new-privileges:true \
        --runtime=runsc --name honor-downloader \
        -v "$HOME/Downloads/honor-downloader:/tmp" --user "$(id -u):$(id -g)" \
        ghcr.io/hellodword/honor-downloader "$@"
    '';
  })
  (pkgs.writeShellApplication {
    name = "gopeed";
    runtimeInputs = with pkgs; [
      coreutils
      docker
    ];
    text = ''
      mkdir -p "$HOME/Downloads/gopeed/Downloads" "$HOME/Downloads/gopeed/storage"
      exec docker run --rm --init --cap-drop=ALL --security-opt=no-new-privileges:true \
        --runtime=runsc --name gopeed \
        -v "$HOME/Downloads/gopeed/Downloads:/app/Downloads" \
        -v "$HOME/Downloads/gopeed/storage:/app/storage" \
        -p 127.0.0.1:9999:9999 --user "$(id -u):$(id -g)" \
        --entrypoint /app/gopeed liwei2633/gopeed "$@"
    '';
  })
  (pkgs.writeShellApplication {
    name = "charles";
    runtimeInputs = with pkgs; [
      coreutils
      docker
    ];
    text = ''
      mkdir -p "$HOME/Downloads/charles"
      exec docker run --rm --init --runtime=runsc --name charles \
        -v "$HOME/Downloads/charles:/home/app" \
        -p 127.0.0.1:5800:5800 -p 8888:8888 -p 8889:8889 \
        ghcr.io/hellodword/charles "$@"
    '';
  })
  (pkgs.writeShellApplication {
    name = "mitm";
    runtimeInputs = with pkgs; [
      coreutils
      docker
    ];
    text = ''
      mkdir -p "$HOME/Downloads/.mitmproxy"
      extra_args=()
      scripts_dir="$HOME/dev/playground/mitmproxy-playground/scripts"
      if [[ -d "$scripts_dir" ]]; then
        extra_args+=(-v "$scripts_dir:/home/mitmproxy/.mitmproxy/scripts" -w /home/mitmproxy/.mitmproxy/scripts)
      fi
      exec docker run --rm --init -t --name mitm --network=host \
        -v "$HOME/Downloads/.mitmproxy:/home/mitmproxy/.mitmproxy" \
        "''${extra_args[@]}" \
        mitmproxy/mitmproxy:dev mitmweb \
        --mode socks5@8889 --mode regular@8888 \
        --web-host 127.0.0.1 --web-port 8890 \
        --ignore-hosts 8.8.8.8:443 --ignore-hosts 8.8.4.4:443 \
        --ignore-hosts dns.google:443 --ignore-hosts dns.google \
        --ignore-hosts 1.1.1.1:443 --ignore-hosts 1.0.0.1:443 \
        "$@"
    '';
  })
  (pkgs.writeShellApplication {
    name = "wg-serve";
    runtimeInputs = with pkgs; [
      coreutils
      docker
    ];
    text = ''
      mkdir -p "$HOME/Downloads/wireguard-config"
      exec docker run --rm --name=wireguard --cap-add=NET_ADMIN \
        -v "$HOME/Downloads/wireguard-config:/config" \
        -e PUID="$(id -u)" -e PGID="$(id -g)" \
        -e TZ=Etc/UTC -e PEERS=1 -e PEERDNS=1.1.1.1 \
        -e PERSISTENTKEEPALIVE_PEERS=all -e LOG_CONFS=true \
        -p 51820:51820/udp \
        --sysctl=net.ipv4.conf.all.src_valid_mark=1 \
        linuxserver/wireguard:latest "$@"
    '';
  })
]
