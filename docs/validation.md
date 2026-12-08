# 开发与验证

验证分为配置求值、产物构建和行为测试，使用 `flake.lock` 中的依赖和合成测试资料。检查定义集中在 [nix/checks.nix](../nix/checks.nix)，CI 作用域与执行分组声明在 [nix/ci.nix](../nix/ci.nix)。

## 开发环境

在持久化的 `~/dev/workspace/` 下使用仓库，按任务选择环境：

```sh
nix develop .#laptop  # 桌面、网络与备份开发、配置求值及静态检查
nix develop .#vps     # 准备 VPS 材料、构建、Colmena 部署和 Worker 发布
```

在不支持嵌套 user namespace 的非特权容器中，使用 `nix develop .#laptop-container` 或 `nix develop .#vps-container` 直接运行未包装的 CLI 工具。Bubblewrap 隔离检查在宿主机或 KVM 虚拟机中执行。

交互 shell、Nix、SSH、SOPS 和项目 Python 脚本以当前用户直接运行。`laptop` 和 `vps` 使用 Bubblewrap 包装下表中的 CLI，保留各工具的原生命令名和参数。两者共用工具策略，Wrangler 使用独立的包定义。[开发环境](../nix/dev-shells.nix)、[工具策略](../nix/dev-tools.nix)、[Wrangler 配置](../nix/wrangler.nix)

| 命令 | 开发环境 | 可访问的资料与权限 | 网络 |
| --- | --- | --- | --- |
| `nixfmt`、`ruff` | 两者 | `rw-work`，可读写工作区以格式化源码 | 隔离 |
| `hujsonfmt` | `laptop` | `rw-work`，可读写工作区中的 JSONC | 隔离 |
| `shellcheck` | 两者 | `ro-host`，只读可见的宿主文件 | 隔离 |
| `restic` | `laptop` | `rw-work`，传入仓库、密码和对象存储所需的环境变量。`unsharePid = false` 保留宿主 PID，备份服务可据此核对仓库锁 | 宿主 |
| `openvpn` | `vps` | `scoped`，按策略只读挂载当前目录和 `/tmp`，允许写入授权的 `$TMPDIR` | 宿主 |
| `actionlint` | 两者 | 只读项目源码，调用沙箱内的 ShellCheck | 隔离 |
| `sing-box` | 两者 | 只读项目源码，读写 `tmp/devtools/network/` | 宿主 |
| `dnsdist`、`dnsproxy`、`go-dnscollector` | `laptop` | 与 `sing-box` 共用 `tmp/devtools/network/` | 宿主 |
| `registry`（distribution） | `laptop` | 只读项目源码，读写 `tmp/devtools/cache/` | 宿主 |
| `oranc` | `laptop` | 读写 `tmp/devtools/cache/` 和 Nix 数据库，访问 Nix store、daemon 和缓存配置 | 宿主 |
| `colmena` | `vps` | 使用 Nix daemon、OpenSSH 和 `nc`，转发 SSH agent。只读挂载 `/etc/ssh`、`~/.ssh`、`/run/site-identity` 与 `tmp/vps/`，遮蔽其中的 `secrets/` 和 `subscriptions/` | 宿主 |
| `wrangler` | `vps` | 只读当前 Worker 源码，Worker 目录中的 `.wrangler/` 使用本次运行的临时空间。登录状态保存在项目根 `.wrangler/` | 宿主 |

表中的 `rw-work`、`ro-host` 和 `scoped` 由 `nix/bwrap.nix` 提供。宿主 CLI 还使用 `hermetic` 处理标准输入输出，使用 `ro-full` 读取宿主文件和完整 Nix store。五种模式的挂载与隔离范围见[权限边界](architecture.md#权限边界)。

`nix/tool-sandbox.nix` 管理其余命令的项目视图。在 Git 工作区内，每个工具的 `tmp/.cache/nixos-config-tools/<工具>/` 包含 `cache/`、`logs/` 和每次调用的临时目录。命令退出时清理本次临时目录。下次调用时，systemd-tmpfiles 清理超过一天的临时内容及三十天未使用的缓存和日志，文件锁保护正在使用的目录。挂载项目源码时，包装器遮蔽 `tmp/`、`.wrangler/`、`.config/`、`.secrets/`、`.codex/`、根级 `keys.txt` 和 `*.key`，再按工具策略开放所需路径。Wrangler 通过 `wrangler.json`、`wrangler.jsonc` 或 `wrangler.toml` 识别 Worker 目录。[项目工具沙箱](../nix/tool-sandbox.nix)

开发 shell 将 `XDG_CACHE_HOME` 和 `TMPDIR` 放在同一缓存根的 `shell/` 下，Go 使用 `go/` 子目录。在持久工作区中，缓存与日志跨注销、重启保留。Nix 使用宿主已有的缓存，daemon 构建使用系统配置的临时目录。沙箱内仍适用宿主的 Unix 文件权限，oranc 发布需要当前用户可访问 Nix 数据库目录。

宿主服务通过 Nix store 路径运行 sing-box。交互式检查或启动本机代理时，在仓库根目录进入 laptop 开发环境，将配置放入网络工具共用的读写目录。

```sh
nix develop .#laptop
install -d -m 700 tmp/devtools/network
# 将本轮需要的 sing-box 配置保存为 tmp/devtools/network/config.json。
cd tmp/devtools/network
sing-box check -c config.json
sing-box run -c config.json
```

Wrangler 的登录与发布流程见 [VPS 维护](vps.md#4-发布与验证-workers)。

## 基础检查

先检查源码和工作流：

```sh
nix build --no-link --print-build-logs .#checks.x86_64-linux.lint
```

该入口覆盖 Nix 格式、Actions、ShellCheck、`gofmt` Go 格式检查、`ruff` Python 静态检查（含循环变量捕获与冗余 `noqa`）、`node --check` JS/MJS 语法校验，以及 JSON、TOML、YAML 的解析检查。CI 在配置缓存代理后、构建执行组前运行同一检查。

## 配置求值

修改共享 Nix 模块、系统组合或 flake 输出后，先通过 `nix flake check --no-build --no-update-lock-file` 快速校验全仓输出求值与模块断言，并可用 `nix run ./infra#ci -- explain` 查看 `outputs.lib.ci` 声明的作用域、VM 分组及更新通道。随后使用与 CI 相同的[统一清单求值入口](../infra/ci/evaluate.py)（`nix run ./infra#ci -- evaluate`）按 `--scope laptop` 或 `--scope remote` 生成执行清单：它通过 `nix-eval-jobs` 求值所选作用域的构建目标与各单 VM 组（worker 按内存预算回收），逐条写入 `evaluation.jsonl`，全部成功后生成 `manifest.json`，供构建、VM 规划与缓存发布使用。

VPS 模块或仅 `remote` 通道输入改动执行 `remote` 作用域，laptop 改动执行 `laptop` 作用域；共享入口执行两组。交付前完成最终工作树对应范围的求值，再按改动选择产物构建和行为测试；继续修改相关配置后重新求值。

```sh
nix run ./infra#ci -- explain --project-dir .
nix flake check --no-build --no-update-lock-file

mkdir -p tmp/ci
state=$(mktemp -d "$PWD/tmp/ci/laptop.XXXXXX")
nix run ./infra#ci -- evaluate \
  --project-dir . --scope laptop --state "$state"

remote_state=$(mktemp -d "$PWD/tmp/ci/remote.XXXXXX")
nix run ./infra#ci -- evaluate \
  --project-dir . --scope remote --state "$remote_state"
```

本机单轨端到端验证可直接调用 `nix run ./infra#ci -- verify --project-dir . --scope laptop`（无本机 KVM 时传入 `--skip-vms` 仅验证求值与非 VM 构建组）或 `--scope remote`。每轮独立执行使用新状态目录，保留事件与证据供复核。

## 检查入口

| 检查 | 负责验证 |
| --- | --- |
| `lint` | 源码格式、静态检查、工作流及配置文件语法，见[基础检查](#基础检查) |
| `sandbox` | Bubblewrap 的 namespace、挂载、凭据遮蔽与信号转发，`nix/dev-tools.nix`（`actionlint`、`sing-box`、`oranc`、`nixfmt`）工具沙箱执行，`bat` `ro-full` 只读视图与 PTY 分页，`adb-server` 监听与客户端包装，Restic 宿主 PID 与缓存，Colmena SSH 访问，`devc` 规则挂载，以及全部声明式 Firejail `.profile` 与生产环境自由软件包的包装器、`.desktop`、自启及 D-Bus 入口校验 |
| `backup` | 文件选取、持久状态、调度、通知；真实 Restic 备份和恢复、独立策略、中断、锁与损坏检测 |
| `vps` | 分别使用 laptop 客户端和 VPS 服务端的真实 Trojan/Hysteria2 认证、订阅授权与换钥、出口 DNS 并发应答与缓存隔离、原生客户端配置、Wrangler HTTPS 交付与客户端识别、证书 Worker 边界 |
| `identity` | 公钥推导、已有身份自动注册、SSH 签名、Git 验签，以及换钥期间新旧身份共存 |
| `network` | 物理链路探测与策略锁、本地规则集优先级和出口选择。运行真实的 dnsdist、dnsproxy、go-dnscollector 和 sing-box，验证 DoT/DoH 竞速、dnstap 日志、FakeIP 记录类型、排除列表与域名恢复 |
| `desktop` | 用 Fontconfig 和 Pango 验证简体中文字形匹配及中西文混排，在无头会话下用 `sway --validate` 校验 Home Manager 生成的 Sway 配置，并在本地 HTTPS 服务下完整验证 `wallpaper.py` 下载、摘要校验、轮换、原子回退与定时状态机 |
| `configuration-*` | 四个场景的服务、会话、存储和持久目录属主契约。`full` 检查完整合成系统、SOPS 凭据清单与钱包 PAM unit，`laptop2` 求值真实主机，`headless` 关闭桌面、应用和生产力工具并核对最小系统默认关闭 Home Manager，`network-off` 强制关闭 `site.network.enable` |
| `git-backup` | 临时 Git 仓库中的本地备份与远端推送 |
| `vm-network-local` | 三节点（`client`、`upstream`、`target`）本机与容器 Lockdown 套件：`underlay` 默认地址族下缺少 `provider.json` 时的冷启动阻断与按有效 IP 选路，未登录 `tailscaled` 与 Docker 双栈网桥共存及 `tailscaled` 崩溃/停止时的宿主与容器流量零干扰隔离，NTS `chronyd`，`--namespace=network` 日志隔离与同日 `maxsize 16M` Mullvad `logrotate` 触发，冷启动首次与 `docker restart` 后的 `oranc`/`harmonia` 共享缓存及 gVisor Bark 通知自愈，`localAccess` 发布端口边界与 KDE Connect（`1716`）局域网单播及 `target` 实收 `255.255.255.255` 广播放行和公网源阻断，显式 HTTP/SOCKS5 代理与 `network-exclude`（`site-direct`、GPG-SSH agent），同 IP 双域名 FakeIP 透明 TCP/UDP 拆分、`fakeip-exclude.jsonc` / `route.d` `reject` / `connection.d` 优先级覆盖热更新与激活失败原子回退，核心守护进程停止与 `SIGKILL` 零泄漏保持，物理链路重连、正常重启与断电恢复，以及持续流量零泄漏审计 |
| `vm-network-overlay` | 四节点（`client`、`peer`、`upstream`、`target`）Overlay 与多跳路由套件：Headscale 登录、NAT 穿透 P2P UDP 直连、双栈 Tailnet 与 MagicDNS、`mullvad-exclude tailscale netcheck`、UDP `41641` 阻断触发 DERP 中继回退与恢复、双栈 Tailscale Exit Node 与 PeerAPI Quad100 DNS 转发、`network-ipv6`（`on` / `underlay` / `off`）状态机与 veth 热插拔 sysctl 协调、CGNAT `100.110.23.0/24` 物理子网直连、Exit Node 运行期间手动 `disconnect` 及 `sing-box` 停止/`mullvad-daemon` `SIGKILL` 隧道拆除时的本机与 Exit Node 双端 WAN 阻断（`blocked()`）及 Tailnet 直连保持、带 `0x80000` 标记的 IPv6 套接口跨网段应答、地址族切换激活失败期间的 IPv6 包守卫保持、显式 WireGuard（`foo`）与 OpenVPN（`bar`）系统接口共存、`/persist` 持久化下无 `provider.json` 冷重启回退 `underlay` 并保持 Lockdown 与 Tailnet 远程救援通道，以及本机与 Exit Node 双源 16 流持续零泄漏审计 |
| `vm-boot-persist` | Sway 登录，Qt6 Fcitx5 中文输入及重启后的词库与学习记录哈希持久化，GPG/SSH 换钥与会话身份自动注册，`nmcli` 保存的 Wi-Fi 配置，`kdeglobals` 与 `kwalletrc` 持久化软链接，`vboxdrv`，以及 Lanzaboote 签名 UKI + LUKS2 图形 Plymouth 口令解锁启动 |
| `vm-sway` | Sway 1920×1080 桌面会话（显示布局、Waybar 护眼切换、本地壁纸渲染、锁屏解锁、Rofi 启动器与电源菜单活动进程提醒），全部声明式 Firejail `.profile` 在真实内核挂载命名空间中的语法与 `/persist` 隔离校验，运行中 CLI（`rg`、`fd`、`bat`、`7z`、`sqlite3`、`qrencode`、`nix-locate`）与 `adb-server` 的 `/proc/<pid>/ns` 及 `/proc/<pid>/root` 实时隔离探测，以及 Firefox 策略、扩展与中文输入端到端交互 |
| `vm-backup` | 完整 `base.nix` 底座下的实际窗口触发、独立仓库、中断和有界关机、重启恢复、陈旧锁恢复、gVisor 通知与补发 |
| `vm-files` | 双节点设备证书认证与撤销、HTTPS 登录和会话、WebDAV、加密 SMB、随机访问码输入与描述文件交付、OpenSSL 3 证书导出、临时分享及请求日志 |
| `vm-vps` | 调用真实 `prepare.py` 产出节点/Worker/订阅材料，验证两台 `512 MiB` RAM 来宾节点（控制节点 `2048 MiB`）的 BIOS/UEFI 镜像启动、扩容与 swap、Colmena 统一凭据下发与 test/boot/switch、Cloudflare HTTP 回源与双栈防火墙、Docker bridge、跨节点协议转发、多承载出口故障切换、系统 DoT 与 NTS、重启回滚及 Wrangler 沙箱 dry-run 打包 |
| `e2e` | 上述七项独立 VM 检查结果的聚合 |

例如，身份脚本的修改先运行：

```sh
nix build --no-link .#checks.x86_64-linux.identity
```

需要更快反馈时，可在开发环境直接运行单元测试与进程场景。以下网络单元测试调用 Bubblewrap 包装的 `hujsonfmt` 和 `sing-box`，需要内核允许创建 user namespace，并在网络工具的读写目录中生成临时规则集。限制 user namespace 的开发容器可通过 `nix build --no-link .#checks.x86_64-linux.network` 运行同一组网络单元测试及进程集成。

```sh
install -d -m 700 tmp/devtools/network
nix develop .#laptop --command env TMPDIR="$PWD/tmp/devtools/network" \
  python3 -sE -m unittest tests.unit.test_backup tests.unit.test_network -v
nix develop .#laptop --command python3 -sE -m tests.integration.backup -v
nix develop .#laptop --command python3 -sE -m unittest tests.integration.secrets -v
```

`network`、`desktop`、`sandbox` 与 `vps` 检查依赖 Nix 构建生成的策略、合成包目录或双输入客户端/服务端二进制夹具，直接通过对应的 `nix build .#checks.x86_64-linux.<name>` 运行；不要求本地命令和 Nix 检查重复执行。

进程场景在所需能力就绪后开始断言。DNS 夹具在统一时间预算内等待普通入口与 bootstrap 入口的 UDP、TCP 解析应答，并持续检查子进程状态；启动失败、场景异常和正常退出都回收已启动的进程。进程诊断输出到 stderr，成功结果通过 stdout 输出，便于 Nix 检查保存结果并同时显示错误现场。

## 完整验收与计时

配置求值通过后，完整项目验收构建所选作用域的系统与开发 shell，运行领域检查、OCI 缓存与多通道更新候选集成，并执行对应作用域的 VM 检查（`laptop` 六项独立单 VM 组，`remote` 一项 `vm-vps`）。系统构建包含 Home Manager。

```sh
# 使用上一步为 laptop 作用域生成的清单依次构建全部非 VM 执行组（private、dependencies 与 drivers，含受限私有产物、系统、开发 shell、领域检查及各 VM .driver）。
nix run ./infra#ci -- run-groups --mode non-vm --state "$state"
```

只验证 VPS 时，可对 `remote_state` 构建 `dependencies` 与 `vm-vps-driver` 后运行 `vm-vps`（或直接运行 `nix run ./infra#ci -- verify --project-dir . --scope remote`）。其 bootstrap 镜像和完整系统都使用 `nixpkgs-remote`。测试通过 SSH 操作真实镜像启动的来宾，覆盖部署、重启和回滚。切换代理出口后，测试在已有 TCP 连接上发送新请求并核对应答。

OCI 缓存、多通道更新候选及远程规则集集成需要创建临时 Nix store、registry 与 Git 上游，使用与 Actions 相同的封闭 CI 工具集（通过 `--nixpkgs-input` 选择 `nixpkgs` 或 `nixpkgs-remote`）：

```sh
ci_tools=$(nix build --no-link --print-out-paths ./infra#ci-tools)
env PATH="$ci_tools/bin" PYTHONNOUSERSITE=1 "$ci_tools/bin/python3" -sE -m tests.integration.cache --nixpkgs-input nixpkgs
env PATH="$ci_tools/bin" PYTHONNOUSERSITE=1 "$ci_tools/bin/python3" -sE -m tests.integration.cache --nixpkgs-input nixpkgs-remote
env PATH="$ci_tools/bin" PYTHONNOUSERSITE=1 "$ci_tools/bin/python3" -sE -m tests.integration.updates
```

本机具备 x86_64 Linux KVM 和所需 Nix system features 时，先准备七项独立 VM 的 `.driver` 环境，再控制并发度执行测试（建议传入 `-j 2` 防止多节点 QEMU 套件同时争抢 CPU 与内存）：

```sh
nix build --no-link \
  .#checks.x86_64-linux.vm-network-local.driver \
  .#checks.x86_64-linux.vm-network-overlay.driver \
  .#checks.x86_64-linux.vm-boot-persist.driver \
  .#checks.x86_64-linux.vm-sway.driver \
  .#checks.x86_64-linux.vm-backup.driver \
  .#checks.x86_64-linux.vm-files.driver \
  .#checks.x86_64-linux.vm-vps.driver
nix build -j 2 --no-link --print-build-logs .#checks.x86_64-linux.e2e
```

`.driver` 包含测试脚本、客体系统和依赖，构建它不会执行测试场景；部分启动磁盘镜像的制作仍需要 KVM。构建 `vm-*` 结果才执行场景；直接构建 `e2e` 也会先准备缺失依赖。已经存在的成功 derivation 可以复用，应区分本轮执行和缓存命中。所有场景都实际运行成功的 VM 阶段耗时，才是完整重新执行的基线。

CI 的三阶段并行分组、动态跳过已缓存 VM、资源安排与报告入口见[工作流说明](ci.md)。上面的原生 Nix 命令使用本机配置的资源限制，并行安排不一定与 CI 相同。

OCI 集成使用真实 Nix 构建、原生构建钩子、临时公共缓存、registry 和合成密钥，验证构建期间按 NAR 体积优先流式发布成功产物、检查点排空收尾、`plan-vms` 缓存探测、无 `.drv` 全新 store 下的 Stage 2 单组按需实例化与限定作用域发布器、Stage 3 `prepare-exports` 对可再分发导出目标的直接缓存替代与对受限聚合产物的按需实例化构建、部分构建失败时的即时反馈、日志与缓存保留，以及 registry 中断时的发布失败。它同时覆盖认证读取、NAR 下载中断后的构建与发布、诊断日志中的凭据隔离、运行时引用、公共与项目缓存去重、许可筛选、跨缓存的签名和内容恢复及事件计时。

更新候选集成使用临时 Git 上游和 Nix 生成的 lockfile，验证 `remote`、`laptop-addons`、`laptop-base` 三条通道独立推进包集、`candidate.bundle` 跨阶段传递，以及目标分支在验证期间前进时的过期候选非零失败保护。`vm-network-local` 另行验证宿主与 Docker 容器通过生产 `oranc` 与 `harmonia` 服务读取缓存。真实 GHCR 权限由 Actions 运行验证。

## VM 场景的分工

VM 测试驱动通过控制通道发送命令。无需输入的 SSH 探测使用 `ssh -n`，Colmena 调用关闭继承的标准输入；需要传入内容的命令使用自己的管道。远端操作设置与服务期限相符的命令超时，预期失败的场景确认具体退出状态和服务结果。诊断命令使用短超时，原始异常与诊断错误分别报告。

后台调度由[测试配置](../tests/vm/background.nix)按场景安排，配置在启动和重启时一致生效。备份与网络场景准备好数据、仓库和模拟上游后，启动对应的真实 timer 或服务；备份场景将 `site-backup-*-notify` 缩短至秒级轮询以加速补发验证，其余状态刷新保留生产调度。Nix 存储、VPS 发布/证书状态与 Docker 镜像等后台清理由场景控制，供正在运行的任务完成工作。`vm-sway` 与 `vm-boot-persist` 使用确定性本地壁纸并延迟自动壁纸下载定时器，HTTPS 壁纸状态机与 Firejail 静态入口契约分别由非 VM 检查 `desktop` 与 `sandbox` 验证。

动态创建的 timer 从调度服务入口控制。异步结果通过对应的操作 ID、消息或状态记录确认，完成记录以原子替换发布。DNS 竞速、备份中断和接口热插拔扫描使用夹具的到达与释放信号：请求进入目标阶段后，再改变网络、停止服务或重连链路。

`vm-sway` 通过 SDDM 登录 1920×1080 Sway 会话，校验显示输出布局、Waybar 护眼模式切换、本地壁纸显示、锁屏解锁、Rofi 快捷键启动与电源菜单活动工作负载提醒；随后在真实 Firejail 挂载命名空间中逐一加载 `home/sandbox.nix` 生成的全部 `.profile` 校验 `/persist` 隔离，在运行中的 `rg`、`fd`、`bat`、`7z`、`sqlite3`、`qrencode` 和 `nix-locate` 进程上通过管道驻留检查 `bwrap` 的 user/net namespace 与可见挂载树，验证桌面用户运行 `adb devices` 时 `~/.android` 以 `0700` 权限初始化且 `adb-server.service` 与 `~/.ssh`、`~/dev`、`/persist`、`/run/user/1000` 隔离；最后在 Firefox 中验证托管策略、预置扩展与 Fcitx5 中文输入，并将各阶段状态导出至 `sway-artifacts-*`。

`vm-boot-persist` 专注跨重启持久化与加密引导边界：在 Sway 会话中通过轻量 Qt6 输入夹具校验 Fcitx5 中文输入及重启后的拼音词库与历史哈希，验证 GPG/SSH 换钥与会话身份自动注册、`nmcli` 保存的 Wi-Fi 连接、`kdeglobals` 与 `kwalletrc` 的持久化软链接，并在启用 Lanzaboote 签名 UKI 与 LUKS2 根分区的 specialisation 中通过图形 Plymouth 提示完成口令解锁启动。

`vm-backup` 用一个代表仓库执行完整维护、canary 和恢复；三个仓库仍覆盖独立状态、策略及失败隔离。场景设定时间后验证自动备份的窗口与补跑。进程集成检查负责 Restic 数据和锁的行为，VM 负责 systemd、启动、关机与通知环境。

网络内核与协议栈验收由两个无重叠的并行套件负责：

- `vm-network-local`（3 节点）负责单机 Lockdown 生命周期与容器/宿主服务边界：在 `underlay` 默认模式下验证冷启动缺少 `provider.json` 时的阻断态、`sing-box.service` 的 `ActiveState=inactive` 与 `Result=success` 及按有效同族地址选路；上线后覆盖未登录 `tailscaled` 与 Docker 双栈网桥的地址族协调及 `tailscaled` `SIGKILL`/停止零干扰隔离、NTS 校时、`--namespace=network` 日志隔离与同日 `maxsize 16M` `site-network-logrotate` 触发、冷启动首次与 `docker restart` 后的 `oranc`/`harmonia` 缓存读取及 gVisor Bark 通知投递、`localAccess` 发布端口与 KDE Connect（`1716`）局域网单播及 `target` 实收广播放行与公网阻断、显式代理与 `network-exclude`、同 IP 双域名 FakeIP 透明 TCP/UDP 拆分、`fakeip-exclude.jsonc` / `route.d` `reject` / `connection.d` 排序覆盖热更新与激活失败原子回退、核心守护进程停止与 `mullvad-daemon` `SIGKILL` 零泄漏保持、手动 `disconnect` 跨链路重连，以及正常重启（保留 FakeIP 映射）与断电恢复（重新解析 A/AAAA，见[FakeIP 与异常退出恢复](network.md#fakeip-与异常退出恢复)）。
- `vm-network-overlay`（4 节点）负责跨网络穿透与多跳出口状态机：覆盖 Headscale 注册、NAT 穿透直连 UDP、双栈 Tailnet 与 MagicDNS、`mullvad-exclude tailscale netcheck`、UDP `41641` 丢包触发 DERP 中继回退与直连恢复、双栈 Exit Node 与 PeerAPI Quad100 DNS 转发、`network-ipv6`（`on` / `underlay` / `off`）切换与 veth 热插拔 sysctl 协调、CGNAT `100.110.23.0/24` 物理子网直连、Exit Node 激活期间手动 `disconnect` 及 `sing-box` 停止/`mullvad-daemon` `SIGKILL` 隧道拆除时的本机与 Exit Node 双端 WAN 阻断（`blocked()`）及 Tailnet 直连保持、带 `0x80000` 标记的 IPv6 套接口跨网段通信、切换 `off` 激活失败期间的 IPv6 包守卫保持、显式 WireGuard（`foo`）与 OpenVPN（`bar`）系统接口共存，以及 `/persist` 持久化下无 `provider.json` 冷重启回退 `underlay` 时保持双端 Lockdown 零泄漏与 Tailnet 远程救援重连。两套网络 VM 均通过持续流量按连接、阶段和序号审计发送与接收零泄漏。

`vps` 检查执行证书 Worker 单元测试并通过 `wrangler dev --local` 提供订阅 HTTPS 服务。`vm-vps` 在沙箱内运行 `wrangler deploy --dry-run` 验证两个 Worker 的打包与状态持久化。

GUI 场景共用[公共桌面驱动辅助代码](../infra/testing/gui.py)。交互期间使用桌面原生的闲置控制，测试自动锁屏时恢复生产调度。中文输入先确认窗口、控件焦点和 Fcitx 的拼音激活状态，再通过 VM 键盘输入。Qt 和网页控件报告预编辑与提交状态；终端以实际读取到的内容确认提交。收到预期中文后，驱动才关闭输入法并继续保存或执行命令。登录和解锁等待当前 greeter 的密码焦点或锁屏程序的就绪信号。

每次输入共用一个单调时钟期限，保留阶段、耗时和应用观察到的状态。OCR 保留识别出的文本行，再合并同一基线的片段；命中和失败都保留截图与识别记录。失败采集分别执行 journal、状态和截图，各自有时间上限；采集和关机错误附在原始失败之后。

涉及调度和输入时序的改动，可以用 [CPU 竞争配置](../tests/vm/cpu-pressure.nix)运行同一场景：

```sh
nix build --no-link --print-build-logs --impure --expr '
  let
    project = builtins.getFlake ("git+file://" + toString ./.);
    test = project.checks.x86_64-linux.vm-sway;
  in import ./tests/vm/cpu-pressure.nix { inherit test; pkgs = test.config.hostPkgs; }
'
```

将 `vm-sway` 换成所需场景。测试和负载进程共用至多四个 CPU，每个 CPU 配置一半时间的竞争负载，测试的总期限相应延长。输出中的 `cpu-pressure.json` 记录实际 CPU 集合、耗时和退出状态。普通执行和竞争执行分别保留结果，复验时核对本轮 VM 启动记录。

原生 VM 驱动将日志和截图写入测试输出，CI 将这些证据收入[诊断制品](ci.md)。本地无 KVM 时可通过 `nix run github:hellodword/agents-misc#vm-test-submit` 将本地求值的测试 derivation 提交至已就绪的远端执行器。

## 验证边界

静态检查、进程集成和 VM 通过，不能代替物理显示器、GPU、无线硬件、真实钱包与服务商的验收。物理启动及恢复约定由具体 host 记录。

文件服务 VM 验证浏览器导航交付的描述文件、响应类型，以及其中设备身份的认证与撤销。Safari 将描述文件交给“设置”安装的提示和流程在 iOS 上确认。

失败后先根据日志判断是配置、场景还是执行环境的问题，再决定重跑范围，并保留定位问题需要的证据。
