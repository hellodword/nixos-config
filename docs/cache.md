# 构建缓存

仓库通过 `infra/` 子 flake 的 `lib.cache`（[infra/nix/cache.nix](../infra/nix/cache.nix)、[infra/nix/public-caches.json](../infra/nix/public-caches.json) 与核心缓存身份 [infra/nix/cache-identity.json](../infra/nix/cache-identity.json)）为 laptop 主机、开发容器、CI 及下游仓库提供统一的公共 HTTPS 缓存与签名 GHCR 二进制缓存（[oranc](https://github.com/linyinfeng/oranc)）配置。本仓连接配置与再分发策略分别由 [cache-config.nix](../nix/cache-config.nix) 和 [cache-policy.nix](../nix/cache-policy.nix) 生成，并通过 [nix/ci.nix](../nix/ci.nix) 的 `outputs.lib.ci.cacheConfig` 对外暴露统一契约。

## 三服务正交本地缓存架构

启用 `site.cache` 与 `site.containers` 的工作站运行三个职责正交的本地 Nix 二进制缓存服务，分别绑定宿主回环与固定容器网桥 `172.17.0.1/16`：

| 服务 | 监听地址 | 客户端与参数 | 职责与安全边界 |
| --- | --- | --- | --- |
| `oranc` | `127.0.0.1:37515` | 宿主 `nix-daemon` 与本机 `ncps` | 无状态将 `HEAD`/`GET` 翻译为 `ghcr.io` OCI 拉取；因包含未鉴权 `PUT` 路由，强制断言仅绑定宿主回环，绝不暴露至容器网桥 |
| `harmonia` | `172.17.0.1:37516` | 开发容器 `?trusted=1&priority=20` | 经 `FreeBind` 套接字零拷贝只读导出宿主 `/nix/store`；因宿主本地构建产物未必携带上游缓存签名，强制断言**严禁作为 `ncps` 上游** |
| `ncps` | `172.17.0.1:37517` | 开发容器 `?priority=30`（无 `trusted=1`），上传走 `/upload` | 统一代理公网 HTTPS 缓存与四路回环 `oranc`（`nixos-config-cache`、`nixos-config-cache-private`、`devcontainers-nix-cache`、`devcontainers-nix-cache-private`），接收容器新编译单包的 `devcontainer-local-1` 签名上传 |

`ncps.service`（[modules/services/containers.nix](../modules/services/containers.nix)）在 `docker.service` 就绪后启动，以 `maxSize = "30G"`、`lruSchedule = "15 * * * *"`、`signNarinfo = false`（原样保留上游与 `devcontainer-local-1` 原始签名）、`analytics.reporting.enable = false`、`allowPutVerb = true`、`requireTrustedSignature = true` 及 `trustedUploadKeys = [ caches.sharedCache.publicKey ]` 运行。其 SQLite 数据库与 NAR 存储持久化于 `/var/lib/ncps`（静态 `ncps:ncps` 属主，`0700`，不纳入 Restic 备份），由 systemd `LoadCredential` 注入 `/persist/etc/nix/oranc.netrc`；容器网桥端口 `{ 37516, 37517 }` 由防火墙与 `inet site-container-caches`（`priority -20`）共同保护，阻断一切非 `lo`/`docker0`/`br-*` 接口的入站连接：

```sh
systemctl status oranc harmonia.socket harmonia.service ncps.service
journalctl -u oranc -u harmonia -u ncps -n 50 --no-pager
nix config show | rg 'substituters|trusted-public-keys|require-sigs'
cache_url=$(nix eval --no-update-lock-file --raw .#lib.ci.cacheConfig.local.uri)
nix store info --store "$cache_url"
curl -fsS http://172.17.0.1:37516/nix-cache-info
curl -fsS http://172.17.0.1:37517/nix-cache-info
```

### 宿主私有缓存凭据（GitHub Classic PAT）

GitHub Packages / Container Registry（`ghcr.io`）在 GitHub Actions 之外仅支持 **Personal access token (classic)**（`ghp_...`）认证，不支持 Fine-grained personal access tokens。为宿主机申请只读拉取令牌时遵循最小权限原则：

1. 在 GitHub 打开 **Settings → Developer settings → Personal access tokens → Tokens (classic) → Generate new token (classic)**。
2. 在权限列表中**仅单独勾选 `read:packages` 子项**（不勾选父项 `write:packages`、`delete:packages` 或顶部的 `repo`，避免界面连带授予私有代码仓库读写权限）。
3. 在宿主机将凭据写入 `0600 root:root` 的 `/persist/etc/nix/oranc.netrc`（宿主 `nix-daemon` 与 `ncps.service` 均通过回环地址 `127.0.0.1` 匹配 Basic Auth 凭据并交由本地 `oranc` 向 `ghcr.io` 换取拉取令牌；该文件绝不挂载进任何 `devc` 开发容器）：

```text
machine 127.0.0.1
login hellodword
password ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

核对文件权限与私有缓存连通性（更新凭据后重启 `ncps.service` 刷新 systemd credential）：

```sh
sudo chmod 0600 /persist/etc/nix/oranc.netrc
sudo chown root:root /persist/etc/nix/oranc.netrc
sudo systemctl restart ncps.service
sudo curl -fsSL --netrc-file /persist/etc/nix/oranc.netrc \
  http://127.0.0.1:37515/ghcr.io/hellodword/nixos-config-cache-private/nix-cache-info
```

### 本机容器上传签名密钥（`devcontainer-local-1`）

本机开发容器向 `ncps` 回写新构建产物时采用 Ed25519 签名鉴权，容器侧始终保持 `require-sigs = true` 且不为 `ncps` 授予 `trusted=1`：

```sh
sudo install -d -m 0755 /persist/etc/nix
nix key generate-secret --key-name devcontainer-local-1 | sudo tee /persist/etc/nix/devcontainer-cache.sec >/dev/null
sudo chown "$(id -u):$(id -g)" /persist/etc/nix/devcontainer-cache.sec
sudo chmod 0400 /persist/etc/nix/devcontainer-cache.sec
nix key convert-secret-to-public < /persist/etc/nix/devcontainer-cache.sec
```

将输出的 `devcontainer-local-1:<公钥>` 写入 [nix/cache-config.nix](../nix/cache-config.nix) 的 `sharedCache.publicKey` 并切换系统代次。

### 开发容器及其他 Nix 客户端

`devc`（[home/containers.nix](../home/containers.nix)、[scripts/containers/devc.sh](../scripts/containers/devc.sh)）在非 `--network=none` 模式下向容器注入 `DEVCONTAINER_HOST_STORE_CACHE_ADDR`（`172.17.0.1:37516`）、`DEVCONTAINER_SHARED_CACHE_ADDR`（`172.17.0.1:37517`）与 `DEVCONTAINER_SHARED_CACHE_PUBKEY`，并在 `/persist/etc/nix/devcontainer-cache.sec` 为可读常规文件时将其只读挂载至 `/run/devcontainer-nix-upload.key:ro`。容器按优先级依次复用镜像层、宿主 `harmonia`（`?trusted=1&priority=20`）与宿主 `ncps`（`?priority=30`，验签 `extra-trusted-public-keys`）；当 `ncps` 可达且存在上传密钥时自动启用 `devcontainer-nix-post-build`，对本地新编译且允许替代的 `$OUT_PATHS` 单包压缩、以 `devcontainer-local-1` 签名并依次 `PUT /upload/nar/<FileHash>.nar.zst` 与 `PUT /upload/<StoreHash>.narinfo`。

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

## 双层签名缓存与跨阶段按需实例化

[nix/ci.nix](../nix/ci.nix) 声明构建组、VM 组与缓存策略，[nix/cache-policy.nix](../nix/cache-policy.nix)（调用 `inputs.infra.lib.cache.mkPolicy`）与 [infra/ci/cache.py](../infra/ci/cache.py) 协同管理**公开与私有双层签名 GHCR 二进制缓存**以及**跨阶段无 store 载荷的按需 `.drv` 实例化**：

- **源码树、受限载荷分层与发布种子筛选**：`flake.outPath` 始终列入 `excludedPaths`；`mkPolicy` 对候选包、`extraRestricted` 与 `extraExcluded`（含启用 unRAR 的 `p7zip`、`anytype`、`anytype-heart`、`google-chrome`、`vscode`、`vscodeServer`、`vscode-pylance` 及其 XWayland、Bubblewrap 与项目工具沙箱外层包装）递归解包 `passthru.unwrapped` / `unwrapped` 检查可再分发性，并对 `bundles` 声明的聚合镜像做输入图传染分析。不可公开再分发的受限产物严禁进入公共缓存，同时自动归入 `privateBuilds`，在配置了 `privateTarget`（如 `hellodword/nixos-config-cache-private` 及下游 `hellodword/devcontainers-nix-cache-private`）的作用域中单独签名发布至私有 GHCR 仓库。`prepare_inventory()`（Stage 1 覆盖全量 `manifest.roots`，Stage 2 通过 `--group <group>` 限定为当前单 VM 组已实例化的 `.drv` 子图及关联 `bundles`）选择允许二进制替代（`allowSubstitutes`）、非本地拼装（`!preferLocalBuild`）且非中间 `kvm` 建盘步骤（仅保留当前作用域 `roots` 顶层任务中的 `kvm` 测试结果）的 derivation 输出作为公共缓存发布种子。
- `Publisher.discover()` 按 `public` 与 `private` 两层独立遍历运行时 `references`：公共层遇到 `excluded` 路径时记录该路径并停止展开其引用；私有层以 `privateBuilds` 输出为种子，发布受限产物及其未进入公共缓存的依赖路径。向 `ghcr.io` 首次推送私有层产物前，发布器使用 `ORANC_PASSWORD` 或 `GITHUB_TOKEN` 作为 Bearer token，向 [GitHub Packages REST API](https://docs.github.com/en/rest/packages/packages) 请求 `GET /users/{owner}/packages/container/{package}`。包名中的斜杠编码为 `%2F`。仅在用户端点返回 404 时再查 `/orgs/{owner}/packages/container/{package}`。只有 HTTP 200 且 JSON 对象中 `visibility` 为 `private` 才允许上传。缺少令牌、请求失败、字段缺失或可见性为 `internal`、`public` 均会阻止发布。
- Stage 1 和 Stage 2 的 `nix-ci` 进程内各有一个发布线程。`post-build-hook` 将已完成的 derivation 和输出原子写入 `/ci/cache/queue/*.json`。线程定期消费队列，在同一把锁下与检查点串行更新各层的待上传集合。每阶段收尾时再检查本地已实现的输出，补齐未触发钩子的路径。即使构建失败也保留 12 分钟排空窗口，每批推送超时取单批上限与剩余时间的较小值。各层的 `cache-checkpoint` 写入 `timings.jsonl`。
- **公共签名缓存（`oranc` / GHCR）的 Ed25519 验签分流**：`nix build` 在 `require-sigs = true` 下统一从公共只读 substituters、共享缓存与目标缓存并发恢复已有产物并写入 `/nix/var/nix/db/db.sqlite`。发布器读取本地 `nix path-info --json` 元数据，在内存中以 `trustedPublicKeys` 校验每条可再分发路径的 Ed25519 指纹签名：
  - 通过当前目标缓存公钥验签的路径计入 `targetHits` 并跳过上传；
  - 通过其他可信上游或共享缓存公钥验签的路径计入 `upstreamHits` 并跳过上传；
  - 无可信签名的本地构建可再分发路径（含密钥轮换后仅带旧签名的路径）列入待上传队列，按 NAR 体积从大到小分批（后台增量每批 16 条、检查点排空每批 64 条，固定并发度 4 及单批超时保护）通过 `oranc push --no-closure --already-signed --excluded-signing-key-pattern 'a^' --zstd-level 3 --max-retry 3` 流式签名写入目标 GHCR 仓库，每批上传成功后按层原子更新 `<state>/published-paths.json` 或 `<state>/private-published-paths.json`。
- **跨阶段轻量传输与按需 `.drv` 实例化**：二进制缓存仅保存已实现的输出路径而不存放 `.drv` 文件或工作树源码，跨阶段 Actions `transfer` 制品也仅携带 `infra/`、`manifest.json`、计时元数据与可选 `update/` Git bundle，不在阶段间打包传输任何 `/nix/store` NAR 归档。Stage 2 VM Runner 在全新 `/nix/store` 上通过 `nix-ci instantiate --group <group>` 仅对所属执行组求值生成 `.drv` 图并校验与 `manifest.json` 一致，再由 Nix 直接从 `oranc` 与上游缓存拉取全部可再分发依赖，仅在本地构建轻量 `preferLocalBuild` 系统拼装项、受限包与 `kvm` 磁盘镜像；Stage 3 `nix-ci prepare-exports` 则优先通过 `nix build --max-jobs 0` 直接替代已发布到 `oranc` 的可再分发 `exportJobs`（无需实例化 `.drv`），仅对排除在公共缓存外的导出目标按需实例化 `.drv` 并构建后链接至 `/ci/jobs/<名称>`。

## CI 签名密钥管理

CI 通过 `--signing-key-file` 传入一次性常规文件，权限必须为 `0600`，不接受符号链接。以 root 运行时，文件必须属于 `root:root`，`nix config show build-users-group` 必须返回 `nixbld`。读取后立即关闭并删除文件。私钥仅保存在内存中，经标准输入交给 `nix key convert-secret-to-public` 核对各层公钥，并通过子进程环境传给 `oranc push`。`nix-ci` 拒绝从自身环境接收 `ORANC_SIGNING_KEY`。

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
