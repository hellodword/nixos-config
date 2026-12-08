# 构建缓存

仓库通过 `infra/` 子 flake 的 `lib.cache`（[infra/nix/cache.nix](../infra/nix/cache.nix)、[infra/nix/public-caches.json](../infra/nix/public-caches.json) 与核心缓存身份 [infra/nix/cache-identity.json](../infra/nix/cache-identity.json)）为 laptop 主机、开发容器、CI 及下游仓库提供统一的公共 HTTPS 缓存与签名 GHCR 二进制缓存（[oranc](https://github.com/linyinfeng/oranc)）配置。本仓连接配置与再分发策略分别由 [cache-config.nix](../nix/cache-config.nix) 和 [cache-policy.nix](../nix/cache-policy.nix) 生成，并通过 [nix/ci.nix](../nix/ci.nix) 的 `outputs.lib.ci.cacheConfig` 对外暴露统一契约。

## 查看状态与客户端配置

### NixOS 主机与容器

启用 `site.cache` 的主机自动配置本地 `oranc` 代理、Nix substituters 与签名公钥（当监听地址非回环且启用了 Docker 时，`oranc.service` 排在 `docker.service` 之后启动，并通过防火墙与 nftables 仅放行回环及本地容器网桥 `docker0`/`br-*` 入站连接；默认开启 `fallback = true` 与 5 秒连接超时，本地代理不可达时自动回退）。同时，启用 `site.containers` 的主机通过 [modules/services/containers.nix](../modules/services/containers.nix) 在容器网桥 `172.17.0.1:37516` 运行只读 `harmonia` 服务（要求宿主保持 `nix.settings.require-sigs = true`，通过 `FreeBind` 套接字激活并随 `docker.service` 预热，防火墙与 nftables 同样仅放行回环及 `docker0`/`br-*`），直接向本机开发容器导出宿主 `/nix/store`（含已验签的远程替代路径与受信任宿主本地构建路径）：

```sh
systemctl status oranc harmonia.socket harmonia.service
journalctl -u oranc -u harmonia -n 50 --no-pager
nix config show | rg 'substituters|trusted-public-keys|require-sigs'
cache_url=$(nix eval --no-update-lock-file --raw .#lib.ci.cacheConfig.local.uri)
nix store info --store "$cache_url"
curl -fsS http://172.17.0.1:37516/nix-cache-info
```

### 开发容器及其他 Nix 客户端

宿主 `devc` 对选定本地镜像执行单次 `docker image inspect` 固定精确 `.Id` 并读取内嵌的 `devcontainers.nix.cache-layout` Label，按契约挂载宿主持久化的 `~/.local/state/devcontainers/cache/<id>`（其中 `nix` 对应容器内 `/var/cache/devcontainer-nix`，挂载即启用跨容器共享 `file://` 缓存，可写时注册同步无锁原子发布的构建后钩子），同时从宿主 NixOS 配置提取网桥端点显式传入 `DEVCONTAINER_LOCAL_CACHE_ADDR`（`oranc`，保持公钥验签）与 `DEVCONTAINER_HOST_STORE_CACHE_ADDR`（`harmonia`，容器校验 `/nix-cache-info` 后启用 `trusted=1`）。容器仅对显式传入的宿主端点启用对应缓存，Nix 按优先级依次复用镜像层、跨容器共享 `file://` 缓存、宿主 `harmonia`（`172.17.0.1:37516`）与 `oranc`（`172.17.0.1:37515`）。

其他通用 Nix 客户端在仓库根目录通过 [scripts/nix-cache.sh](../scripts/nix-cache.sh)（委托 [infra/scripts/nix-cache.sh](../infra/scripts/nix-cache.sh) 以 `--config-file nix/cache-config.nix` 离线 `--store dummy://` 求值；下游项目可直接调用 `infra/scripts/nix-cache.sh --project-dir <dir>` 求值 `.#lib.ci.cacheConfig.<scope>.text`，当 `outputs.lib.ci.cacheConfig` 为 `null` 时直接报错拒绝空配置）查看或安装持久配置：

```sh
bash scripts/nix-cache.sh print
bash scripts/nix-cache.sh install
nix config show | rg 'substituters|trusted-public-keys|require-sigs'
nix develop .#laptop
```

无本地代理的环境使用 `bash scripts/nix-cache.sh install --public-only`（CI 容器使用 `--ci` 选择 `127.0.0.2:37515` 回环代理）。非 NixOS 的多用户 Nix daemon 环境由管理员执行 `sudo bash scripts/nix-cache.sh install --system && sudo systemctl restart nix-daemon.service`。

### 本地验证与升级 `oranc`

`oranc` 在 `infra/flake.lock` 中锁定并跟随 `infra` 的 `nixpkgs` 与 `treefmt-nix` 输入，由子 flake 统一管理构建工具链与缓存客户端。单独升级并验证：

```sh
nix flake update oranc --flake ./infra
nix flake update infra
nix build --no-link ./infra#oranc .#oranc
ci_tools=$(nix build --no-link --print-out-paths ./infra#ci-tools)
PATH="$ci_tools/bin:$PATH" python3 -sE -m tests.integration.cache --nixpkgs-input nixpkgs
PATH="$ci_tools/bin:$PATH" python3 -sE -m tests.integration.cache --nixpkgs-input nixpkgs-remote
```

## 公共签名缓存与运行内受限增量传递

[nix/ci.nix](../nix/ci.nix) 声明构建组、VM 组与缓存策略，[nix/cache-policy.nix](../nix/cache-policy.nix)（调用 `inputs.infra.lib.cache.mkPolicy`）与 [infra/ci/cache.py](../infra/ci/cache.py) 严格区分**对外公开的签名 GHCR 二进制缓存**与**单次工作流内部的跨阶段 store 增量归档**：

- **源码树、受限载荷隔离与发布种子筛选**：`flake.outPath` 始终列入 `excludedPaths`；`mkPolicy` 对候选包、`extraRestricted` 与 `extraExcluded`（含 `anytype`、`anytype-heart`、`google-chrome`、`vscode`、`vscodeServer` 及其外层包装）递归解包 `passthru.unwrapped` / `unwrapped` 检查可再分发性，并对 `bundles` 声明的聚合镜像做输入图传染分析，排除内嵌受限内容的产物。`prepare_inventory()` 选择允许二进制替代（`allowSubstitutes`）、非本地拼装（`!preferLocalBuild`）且非中间 `kvm` 建盘步骤（仅保留 `manifest.roots` 顶层任务中的 `kvm` 测试结果）的 derivation 输出作为公共缓存发布种子。
- `Publisher.discover()` 沿产物的运行时 `references` 遍历 closure，遇到 `excluded` 路径时记录该路径并停止展开其引用。
- **公共签名缓存（`oranc` / GHCR）的 Ed25519 验签分流**：`nix build` 在 `require-sigs = true` 下统一从公共只读 substituters、共享缓存与目标缓存并发恢复已有产物并写入 `/nix/var/nix/db/db.sqlite`。发布器读取本地 `nix path-info --json` 元数据，在内存中以 `trustedPublicKeys` 校验每条可再分发路径的 Ed25519 指纹签名：
  - 通过当前目标缓存公钥验签的路径计入 `targetHits` 并跳过上传；
  - 通过其他可信上游或共享缓存公钥验签的路径计入 `upstreamHits` 并跳过上传；
  - 无可信签名的本地构建可再分发路径（含密钥轮换后仅带旧签名的路径）列入待上传队列，由独立旁路容器（`nix-ci cache start` / `checkpoint` / `stop`）按 NAR 体积从大到小分批（后台增量每批 16 条、检查点排空每批 64 条，固定并发度 4 及单批超时保护）通过 `oranc push --no-closure --already-signed --excluded-signing-key-pattern 'a^' --zstd-level 3 --max-retry 3` 流式签名写入目标 GHCR 仓库，每批上传成功后原子更新 `<state>/published-paths.json`。
- **运行内跨阶段增量归档（`store/delta.nar.zst`）**：Stage 1 完成公共缓存检查点排空与 `nix-ci plan-vms` 后，`nix-ci cache export-delta` 仅扫描未命中缓存的 Stage 2 VM `.driver`（及按需启用的 Stage 3 `exportJobs`）闭包，过滤掉已写入 `published-paths.json` 或已携带有效可信签名的路径，仅将剩余未发布路径（包括 `flake.outPath`、本地测试脚本/夹具、受限软件包或非默认分支未签名构建产物）按拓扑顺序导出为 `store/delta.nar.zst` 并附带 SHA-256 校验清单 `delta-manifest.json`，作为保留 1 天的 Actions 传输制品交由同次运行的 Stage 2/3 Runner 通过 `nix-ci cache import-delta` 校验导入。这样既确保受限载荷与工作树源码永不进入公开 GHCR 缓存，又避免后续并行 VM Runner 重复编译 Stage 1 已构建的 `.driver` 闭包。

## 签名密钥管理

首次创建 Ed25519 缓存签名密钥对（已有缓存身份时直接复用原私钥，轮换时使用新 key-name 如 `nixos-config-2`）：

```sh
(
  set -euC
  umask 077
  signing_key="${XDG_STATE_HOME:-$HOME/.local/state}/nixos-config/cache/nixos-config-1.secret"
  mkdir -p -- "$(dirname -- "$signing_key")"
  nix key generate-secret --key-name nixos-config-1 > "$signing_key"
  nix key convert-secret-to-public < "$signing_key"
)
```

将输出的公钥填入 `infra/nix/cache-identity.json` 的 `publicKey`，并将私钥离线备份后写入 GitHub Actions Secret：

```sh
signing_key="${XDG_STATE_HOME:-$HOME/.local/state}/nixos-config/cache/nixos-config-1.secret"
gh secret set NIX_CACHE_SIGNING_KEY < "$signing_key"
```
