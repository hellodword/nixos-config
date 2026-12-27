# 主机维护

主机在 `flake.nix` 的 `nixosConfigurations` 中注册。以下命令在仓库根目录运行，先指定目标主机：

```sh
host=laptop2  # 换成要维护的主机
nix eval --json .#nixosConfigurations --apply builtins.attrNames
```

## 日常构建、切换与重启升级

```sh
nix build --out-link result ".#nixosConfigurations.${host}.config.system.build.toplevel"
sudo nixos-rebuild switch --flake ".#${host}"
```

系统 closure 包含 NixOS 服务与 Home Manager 用户配置。`sops-nix` 在目标机激活时解密凭据。见[凭据指南](secrets.md)。

调整内核、initrd、持久挂载、物理网络配置或 `site.network.enable` 时，用 `nixos-rebuild boot` 安装下次启动的代次，核对启动项后重启。日常切换 Wi-Fi、应用本机节点和分流规则均在运行期间生效。见[网络指南](network.md#日常操作与排障)。

```sh
sudo nixos-rebuild boot --flake ".#${host}"
sudo bootctl list
```

重启后检查 `sudo sbctl status`、`systemctl --failed`、`systemctl --user --failed` 与 `backup-status`。启用 `site.network.enable` 时，再用 `net` 与 `net ipv6 status` 核对门禁、地址族与服务状态。构建缓存的持久配置见[构建缓存](cache.md)。

## Flake 输入与子 Flake 依赖更新

根仓库的 `nixpkgs` 跟随 `./infra` 子 flake 的 `nixpkgs`。运行 `nix run ./infra#ci -- explain` 查看当前输入归类、自动更新通道和对应命令。定时更新和手动重跑都通过 GitHub Actions 的 **Update flake inputs** 入口。 [CI 工作流](ci.md#触发入口与更新通道)

重跑更新前先查看 `finalize` 摘要。如果目标分支已包含候选 SHA，合并步骤会确认已有合并、清理残留候选分支并返回原 SHA。如果报告 `merged=false` 和 `remote_head`，则从最新默认分支重新运行对应通道。

缓存发布失败时，先检查该阶段诊断中的 `cache/status.json`、`publisher.log` 和 `timings.jsonl`。若构建失败，检查原始构建日志，并通过 `cache-checkpoint` 核对 12 分钟收尾结果。签名初始化失败时核对 `nixbld` 成员、实际 `build-users-group` 和[一次性密钥文件要求](cache.md#ci-签名密钥管理)。私有包检查失败时，在 GitHub Packages 确认包为 **Private** 且源仓库具备读写权限，再重跑工作流。

手动更新根输入时运行 `nix flake update <名称>`。手动更新子 flake 输入时运行 `nix flake update <名称> --flake ./infra`，接着运行 `nix flake update infra`，将根锁指向新的子 flake。

锁文件仅通过 `nix flake lock` / `nix flake update` 更新（更新子目录 flake 时使用 `./infra` 或 `"git+file://$PWD?dir=infra"`）。本地推进依赖后，按 [验证指南](validation.md#配置求值) 执行对应范围的清单求值与行为检查：

```sh
nix flake update catppuccin-fcitx5
nix build --no-link ".#nixosConfigurations.${host}.config.system.build.toplevel"
```

## 回退与激活故障处理

可从 UEFI 启动菜单选择上一代次，或在运行中立即回退：

```sh
sudo nixos-rebuild switch --rollback
```

系统回退切换程序与服务声明，`/persist` 中的应用数据库、钱包与本机偏好保持当前状态；如需回退应用数据，先将备份快照恢复到独立目录审阅（见 [备份与恢复](backup.md)）。

排查 Home Manager 激活冲突：

```sh
login_user=$(id -un)
systemctl status "home-manager-${login_user}.service"
journalctl -b -u "home-manager-${login_user}.service"
```

若日志指出普通文件阻挡了声明式链接，先退出对应应用，用 `findmnt -T <路径>` 确认挂载归属，将该文件备份移开或合并至本机可写入口，再执行 `sudo systemctl restart "home-manager-${login_user}.service"`。

## 裸机安装与离线引导恢复

使用 tmpfs 根与持久化子卷的笔记本按以下顺序完成裸机初始化或灾难恢复（完整命令实例见 [laptop2 裸机安装与恢复](../hosts/laptop2/README.md#裸机安装与离线引导恢复)）：

1. **LUKS2 分区与口令注册**：若 `disko.nix` 使用临时密钥文件（如 `/tmp/crypt.key`）建表，先在安装介质内存生成临时密钥并执行 `system.build.diskoScript`，随后用 `cryptsetup luksAddKey` 注册开机交互口令，并用 `luksRemoveKey` 移除临时密钥槽与明文文件。
2. **Secure Boot 身份准备**：创建 `0700` 权限的 `/mnt/persist/etc/secureboot`（恢复离线备份的密钥对，或在 UEFI Setup Mode 下通过 `sbctl create-keys` 初始化并在进入系统后 `sbctl enroll-keys --microsoft`），确保 `nixos-install` 期间 Lanzaboote 可签发 UKI。
3. **离线引导凭据与数据恢复**：
   - 将离线保存的 SOPS age 私钥安装到 `/mnt/persist/var/lib/sops-nix/keys.txt`（`root:root`、`0600`），供首次启动解密登录密码、Wi-Fi、备份与身份密文；
   - 将初始代理节点配置安装到 `/mnt/persist/usr/local/etc/sing-box/outbounds.json`（`root:root`、`0600`），使 Lockdown 与代理链路在首次启动即可连通；
   - 使用离线 Restic 凭据将最新快照恢复至临时目录校验后，按原属主与权限拷回 `/mnt/persist`（含 `/etc/ssh`、`tailscale`、`~/.gnupg`、KWallet、Fcitx5 及核心应用数据）。
4. **系统安装与启动验收**：运行 `sudo nixos-install --no-root-passwd --flake ".#${host}"`，重启后核对 `sudo sbctl status`、`systemctl --failed`、`net`、`net check`、`ssh-add -L` 与 `backup-status`。

## Docker 维护

[容器模块](../modules/services/containers.nix) 启用 `local` 轮转日志驱动、`live-restore`、每周自动 `docker-prune`（清理停止的容器、未使用网络、悬空镜像与构建缓存，保留命名卷及带 `org.nixos-config.service` 标签的通知服务资源），以及每日 `site-devcontainer-cache-prune.timer`。后者以普通用户身份调用 `devcontainer-cache-prune`（[scripts/containers/prune_caches.py](../scripts/containers/prune_caches.py)），与 `devc` 通过共享/排他文件锁协调启动与空闲检测，容忍容器在枚举与检查之间瞬态退出，对本地 `devcontainers-dev:latest` 镜像执行单次 `docker image inspect` 同时固定精确 `.Id` 与 `devcontainers.nix.cache-layout` Label，以 `--pull=never --entrypoint /usr/bin/devcontainer-runtime` 在无网络、降权隔离容器内直接运行 `prune-caches`（`--dry-run` 以 `:ro` 只读挂载全部宿主缓存目录且不创建目录，无活动容器挂载 `~/.local/state/devcontainers/cache` 时自动启用 `--idle` 深度回收，本地尚未拉取镜像时跳过）：

```sh
docker system df
systemctl list-timers docker-prune.timer site-devcontainer-cache-prune.timer
journalctl -u docker-prune.service -u site-devcontainer-cache-prune.service -n 50 --no-pager
devcontainer-cache-prune --dry-run
```

## 增加主机

1. 在 `hosts/<名称>/` 声明硬件配置、Disko 分区、启动方案、主机名、用户名、UID，以及系统与 Home Manager 的 `stateVersion`。
2. 导入 `profiles/laptop`（或所需功能模块，无头服务器可直接导入 `./modules` 并保持 `site.home.enable = false`），按实际预算设置备份目标与网络公告。
3. 在 `.sops.yaml` 注册新主机的 age 公钥规则，准备 `hosts/<名称>/secrets/*.sops.yaml`，并通过 `lib/credentials.nix` 绑定运行时凭据。
4. 在 `flake.nix` 的 `nixosConfigurations` 注册主机，完成清单求值与构建验证；如需纳入托管 CI，同步更新 `nix/ci.nix` 与 `.github/workflows/ci.yml`。
