# 配置、脚本与状态

`flake.nix` 注册主机、开发环境和检查。找到一项行为时，先看由谁选择它，再看模块如何装配服务，最后跟到服务执行的脚本。

| 位置 | 负责的内容 |
| --- | --- |
| `hosts/<名称>/` | 硬件、启动、用户与版本、凭据位置、实际备份目标及主机特定策略 |
| `profiles/laptop/` | 桌面与工具组合、持久状态清单、备份范围、共同网络默认值 |
| `profiles/vps/` | 轻量持久系统、SSH 登录和资源默认值 |
| `modules/` | 能力选项、NixOS 服务和软件装配 |
| `home/` | 随系统激活的用户配置，包括 CLI、应用、桌面与状态栏 |
| `lib/` | 策略组合、凭据字段绑定和共享服务设置 |
| `infra/` | 公共基础设施子 flake（共享 `nixpkgs`/`treefmt-nix`/`oranc`、`nix-ci` 与 `runner.sh` 执行器及 `lib.{cache,ci,testing}`） |
| `nix/` | 包定制、工具包装、检查、`outputs.lib.ci` 与缓存策略 |
| `scripts/` | 系统服务及本地维护命令的运行逻辑 |
| `.github/workflows/` | GitHub 事件、权限及 `reusable-{verify,update}.yml` 三阶段分布式工作流编排 |
| `tests/` | 合成配置、行为与进程检查、原生 NixOS VM 场景 |

## 配置归属

本仓库是受管主机和 VPS 期望配置的唯一来源。公开声明、SOPS 密文和读取它们的工具一起维护，部署配置与订阅由这些输入生成。

笔记本在主机目录声明用户名、UID、系统与 Home Manager 的 `stateVersion`、磁盘和密钥位置，并在 flake 中注册。VPS 从私有 inventory 生成 Colmena hive，按节点组合服务模块。两类系统的包集分别锁定与更新，客户端和服务端通过共享协议场景验证兼容性。profile 维护同类机器的共同选择，测试使用独立的合成资料。

Home Manager 使用系统的 `pkgs`，通过 NixOS 模块构建和激活用户配置。用户激活产物包含在系统 closure 中。见[主机维护](maintenance.md)。

能力通过 `site.*.enable` 和原生 NixOS 选项选择。laptop profile 默认启用 `site.network.enable`，统一提供加密 DNS 竞速、sing-box 分流、FakeIP 和 Mullvad Lockdown。Tailscale 由 `services.tailscale.enable` 独立控制。桌面会话采用 Sway。非自由软件的许可声明与选择它的模块放在一起，Home Manager 与系统共用这项策略。

## 从服务找到脚本

| 行为 | 配置入口 | 运行逻辑 |
| --- | --- | --- |
| 备份 | [服务与策略](../modules/services/backup.nix) | [Restic 作业、调度、状态与通知](../scripts/backup) |
| 网络切换 | [策略模块](../modules/network/policy.nix) | [生成、应用与回退](../scripts/network/runtime_policy.py) |
| 桌面电源菜单 | [桌面配置](../home/desktop.nix) | [进程提醒与电源操作](../scripts/desktop/power.py) |
| 壁纸 | [会话与定时任务](../modules/desktop/wallpaper.nix) | [恢复、轮换与下载](../scripts/desktop/wallpaper.py) |
| SSH/GPG | [系统和用户服务](../modules/core/cli.nix) | [公钥发布与身份注册](../scripts/secrets/identity.py) |
| 开发容器与临时端口转发 | [用户容器包装](../home/containers.nix) | [缓存布局解析](../scripts/containers/cache_layout.py)、[前台端口转发 CLI](../scripts/containers/port_forward.py) |
| 开发容器缓存回收 | [容器服务与定时任务](../modules/services/containers.nix) | [空闲检测与隔离容器清理](../scripts/containers/prune_caches.py) |
| CI | [工作流](../.github/workflows)、[可复用验证](../.github/workflows/reusable-verify.yml)、[可复用更新](../.github/workflows/reusable-update.yml)、[CI 契约](../nix/ci.nix) | [清单求值、构建、缓存与更新](../infra/ci) |
| VPS 与订阅 | [节点和服务](../modules/vps)、[部署](../nix/vps.nix) | [部署材料与客户端生成](../scripts/vps)、[Worker](../workers) |

脚本按运行责任组织：网络的 `runtime_policy.py` 协调输入、候选校验和激活，`dns_policy.py` 分别规划解析器与生成 dnsdist 配置；VPS 的 `model.py` 校验声明和关系，`clients.py` 输出客户端格式，`prepare.py` 写出部署材料。共享测试进程放在 `tests/fixtures/`，由需要它们的场景引用。

脚本选 Python 是为了文件状态、结构化数据和进程协调；简单线性调用留在 shell 或 Nix 服务定义。网络规则中的 Go 辅助程序使用实际 RE2 语义，避免以另一种正则实现近似判断规则。

## 持久状态

`site.storage.persistRoot` 指定 Nix store 外的持久挂载位置，默认 `/persist`。模块据此派生 SOPS key、Restic 源和本机策略路径。改变位置需要同时处理磁盘挂载与已有数据，不能只改一个选项后切换。

laptop profile 的持久清单独立于功能开关。禁用应用后数据仍可通过原路径访问，必要的状态所有者也继续存在。impermanence 使用 bind mount 保存应用可写目录。需要原子替换的单文件配置（如 KWallet 与 KDE 外观配置）通过持久链接管理。已有目录权限和原生服务的 `StateDirectory` 设置都参与实际权限结果。

系统声明、应用可写偏好和恢复资料各有入口，详见[本机配置](local-state.md)。持久化清单覆盖正常使用所需的状态和缓存；备份只选择[备份范围](backup.md)中的资料。现有仓库状态、调度记录和通知队列随持久根保留。

`lib/credentials.nix` 统一 laptop 的 SOPS 字段绑定，host 提供密文目录、用户名和备份目标，凭据在目标机运行时解密。VPS 的整份 inventory 在维护机解密，Colmena 按节点上传 root-only 的运行文件；系统与凭据代次共同支持回滚。操作入口见 [VPS](vps.md)。

证书由最终 `security.pki.caBundle` 管理，网络服务和通知镜像使用同一信任来源。公共构建及发布范围见[缓存](cache.md)。

## 权限边界

宿主机持有 GPG/SSH 身份、SOPS 解密材料与长期桌面会话；AI 编码 Agent 不在宿主机直接运行，一律进入 `devc` 开发容器工作，宿主机侧沙箱专注约束日常 CLI 工具与桌面应用。受限第三方工具按配置在 Docker 或 `runsc`（gVisor）容器中运行。CLI 的 Bubblewrap 包装器清空继承的环境，按声明传入变量，并将终止信号及终端窗口尺寸变化（`SIGWINCH`）转发给沙箱进程。通用 CLI 和项目工具共用只读 terminfo 数据库，保留 `TERM` 并设置默认 `TERMINFO_DIRS`。项目工具按策略挂载工作区、缓存、临时目录与所需凭据（`project = false` 时同样遮蔽当前工作目录下的敏感文件与凭据目录，收到中断信号超过 30 秒仍未退出时强制终止沙箱）。[容器入口](../home/containers.nix)、[项目工具沙箱](../nix/tool-sandbox.nix)

`nix/bwrap.nix` 提供五种文件访问模式。除 `ro-full` 外，各模式按工具闭包挂载 Nix store 路径。[Bubblewrap 配置](../nix/bwrap.nix)

| 模式 | 宿主文件与运行时边界 |
| --- | --- |
| `hermetic` | 提供工具闭包、最小系统视图和私有 `/tmp`，通过参数与标准输入输出处理数据。 |
| `ro-host` | 只读挂载 home、`/etc`、`/tmp` 和符合条件的工作目录，遮蔽 SSH/GPG/Android 身份、浏览器与编码 Agent 配置（含 Firefox/Chrome、Codex、Gemini、OpenCode）、备份、项目凭据以及 `/tmp` 下的 X11/ICE/SSH/tmux/Kitty 套接字。用于 `rg`、`fd` 等搜索工具。 |
| `rw-work` | 在 `ro-host` 的读取与遮蔽范围内开放 `~/dev`、`~/Documents` 等工作子目录、`/tmp` 及符合条件的外部工作目录供写入，同时将已发现仓库的 `.git` 元数据重新只读挂载；未显式传入缓存目录时回退至沙箱私有的 `0700` 临时缓存目录。 |
| `scoped` | 按工具逐项声明只读和可写路径，沿用同一敏感凭据与 `/tmp` 套接字遮蔽基线，可显式授予所需的状态目录、文件或套接字。 |
| `ro-full` | `bat` 按宿主用户权限只读访问普通文件，包括凭据、备份、`/persist` 和完整 Nix store。使用独立网络 namespace、私有 `/dev` 和 `0700` 的 `TMPDIR=/run/bwrap-tmp`。 |

`ro-full` 只读挂载 `/nix/store` 和存在的 `/nix/var/nix/profiles`。在 `/run` 下，只读挂载存在的 `current-system`、`booted-system`、`nixos` 与 `site-identity`。沙箱自行提供 `/proc`、`/dev`、`/bin/sh`、`/bin/bash` 和最小用户与组信息，宿主 sysfs 保持隔离。宿主 `/tmp` 中的普通文件可读，X11、ICE、SSH、tmux 和 Kitty 的约定套接字路径、用户运行目录与 SSH agent 套接字受到隔离。其他可见的路径型 Unix 套接字按宿主权限接受连接。该模式禁止共享宿主网络、音频套接字和 USB 设备。

处理外部内容的桌面程序同样通过无特权 Bubblewrap（`scoped` 模式）运行，结合 `wp_security_context_v1` Wayland 安全上下文代理、按应用最小授权的 `xdg-dbus-proxy`、GPU `/dev/dri` 直通及 X11 Electron 应用专用的私有 `xwayland-satellite`；浏览器与 Electron 应用保留其内部嵌套 user namespace 进程沙箱，单进程工具默认启用 `--disable-userns`。VS Code Dev Containers 和 Kitty 通过常规桌面入口访问开发环境。文件访问范围见[桌面指南](desktop.md#应用隔离)和[桌面沙箱配置](../home/sandbox.nix)。

后台桌面服务以 systemd 隔离各自的 home 状态和运行目录。dnsdist、oranc、harmonia、ncps 处理网络输入，使用独立身份、只读系统及设备/能力限制；harmonia 进一步通过套接字激活运行在独立私有网络命名空间，并由容器缓存回收服务在 `--network none` 的临时容器内清理容器可写缓存树。LuaJIT 所需的内存执行能力仅对 dnsdist 保留。整机接管由 Mullvad 与早启动内核闭锁表 `inet site_boot_veto` 完成，sing-box 通过用户态 WireGuard endpoint 接收流量，并用 `alloc-in` FakeIP 恢复域名。引擎以专用用户运行，保留物理出口绑定及可选原生 endpoint 所需的网络能力；配置生成先在无网络、只读输入的独立沙箱完成，发布进程仅控制声明的服务。

Restic 按仓库分离可写状态与 cache，源目录只读。开发 shell 中的 Restic 保留宿主 PID，备份服务据此核对仓库锁的所有者。Bubblewrap 包装器将终止信号转发给沙箱进程组，使 Restic 能在取消时释放仓库锁。使用独立 PID namespace 的命令由 Tini 担任 PID 1，负责转发信号和回收子进程。Apprise/Bark 使用各自的 gVisor 容器和运行时凭据。用户服务 `adb-server` 按需启动，只监听 `127.0.0.1:5037`，可访问 USB 和 `~/.android`。宿主 `adb` 客户端与 `fastboot` 使用各自的 Bubblewrap 配置。

开发 shell 按工具声明网络、工作目录与凭据的访问范围。Colmena 只读挂载 SSH 配置、运行时身份与 `tmp/vps`，转发 SSH agent，并遮蔽 `tmp/vps/secrets` 与 `tmp/vps/subscriptions`。各工具的规则见 [dev-tools.nix](../nix/dev-tools.nix)。

服务限制由 systemd 表达，共享设置位于[系统服务隔离](../lib/service-hardening.nix)和[桌面服务隔离](../lib/desktop-service-hardening.nix)，具体权限由服务模块选择。

未包装的图形用户服务（如状态栏、通知和显示管理）仍使用宿主会话 socket，包括用户 D-Bus 和窗口管理器 IPC；这些接口保留了会话级权限，文件系统限制约束的是进程的直接访问，因此这些服务与桌面会话处于同一信任范围。Bubblewrap 沙箱化的桌面应用与 KDE Connect 用户服务则只暴露受 `wp_security_context_v1` 标记的 Wayland 代理套接字和经 `xdg-dbus-proxy` 过滤的总线规则；文件选择器可见范围由其文件系统视图决定。

[基础模块](../modules/core/base.nix)将 io_uring 限于具有 `CAP_SYS_ADMIN` 的进程，减少桌面进程可达的内核接口。普通用户及受限应用需要使用其他 I/O 接口。
