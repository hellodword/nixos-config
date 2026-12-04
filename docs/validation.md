# 开发与验证

验证分为配置求值、产物构建和行为测试，使用 `flake.lock` 中的依赖和合成测试资料。检查定义集中在 [nix/checks.nix](../nix/checks.nix)。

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

修改共享 Nix 模块、系统组合或 flake 输出后，使用与 CI 相同的[统一清单求值入口](../infra/ci/evaluate.py)（`nix run ./infra#ci -- evaluate`）。它通过 `nix-eval-jobs` 分别求值系统、开发环境、配置场景和各组 VM，再合并执行组、缓存与更新策略；worker 按内存预算回收。每个条目的结果保存在 `evaluation.jsonl`，全部成功后生成 `manifest.json`，供构建与缓存发布使用。

VPS 模块或仅 `nixpkgs-remote` 的升级执行 remote 清单，laptop 改动执行 laptop 清单；共享入口执行两组。共享模块的影响范围沿实际使用者确定，涵盖导入它的系统与测试组合。交付前完成最终工作树对应范围的求值，再按改动选择产物构建和行为测试；继续修改相关配置后重新求值。

```sh
mkdir -p tmp/ci
state=$(mktemp -d "$PWD/tmp/ci/laptop.XXXXXX")
host=laptop2  # 换成要验证的主机
nix run ./infra#ci -- evaluate \
  --project-dir . --select "{\"scope\":\"laptop\",\"hostName\":\"$host\"}" --state "$state"

remote_state=$(mktemp -d "$PWD/tmp/ci/remote.XXXXXX")
nix run ./infra#ci -- evaluate \
  --project-dir . --select '{"scope":"remote","hostName":""}' --state "$remote_state"
```

每轮验证创建新目录，并在该轮的求值、构建和报告命令中沿用它。重试保留每次执行的事件与证据；交付时核对最终工作树生成的清单。

## 检查入口

| 检查 | 负责验证 |
| --- | --- |
| `lint` | 源码格式、静态检查、工作流及配置文件语法，见[基础检查](#基础检查) |
| `sandbox` | Bubblewrap 的 namespace、挂载、凭据遮蔽和信号转发，Restic 的宿主 PID、Colmena 的 SSH 访问，以及 Firejail 的命令、桌面、自启和 D-Bus 入口 |
| `backup` | 文件选取、持久状态、调度、通知；真实 Restic 备份和恢复、独立策略、中断、锁与损坏检测 |
| `vps` | 分别使用 laptop 客户端和 VPS 服务端的真实 Trojan/Hysteria2 认证、订阅授权与换钥、出口 DNS 并发应答与缓存隔离、原生客户端配置、Wrangler HTTPS 交付与客户端识别、证书 Worker 边界 |
| `identity` | 公钥推导、已有身份自动注册、SSH 签名、Git 验签，以及换钥期间新旧身份共存 |
| `network` | 物理链路探测与策略锁、本地规则集和出口选择。运行真实的 dnsdist、dnsproxy、go-dnscollector 和 sing-box，验证 DoT/DoH 竞速、dnstap 日志、FakeIP 记录类型与域名恢复 |
| `desktop` | 用 Fontconfig 和 Pango 验证简体中文字形匹配及中西文混排，用 `sway --validate` 校验 Home Manager 生成的会话配置 |
| `configuration-*` | 四个场景的服务、会话、存储和持久目录属主契约。`full` 检查完整合成系统、SOPS 凭据清单与钱包 PAM unit，`laptop2` 求值真实主机，`headless` 关闭桌面、应用和生产力工具，并核对最小系统默认关闭 Home Manager，`network-off` 强制关闭 `site.network.enable` |
| `git-backup` | 临时 Git 仓库中的本地备份与远端推送 |
| `vm-network` | `target` 节点上的 `devTools` 工作流。客户端验证多网卡按有效 IP 选路、离线或缺少 provider 时代理为 `inactive`、手动 `disconnect` 跨链路重连生效，以及 Lockdown 下的 DNS、容器与双栈流量。探测异常后的 1 秒重试由配套的 `network` 单元测试验证 |
| `vm-backup` | 完整 `base.nix` 底座下的实际窗口触发、独立仓库、中断和有界关机、重启恢复、陈旧锁恢复、gVisor 通知与补发 |
| `vm-desktop` | Sway 登录、锁屏、钱包、HTTPS 壁纸与显示布局。用 Qt6 测试 Fcitx5 输入并核对重启后的词库和学习记录，验证 GPG/SSH 换钥、`nmcli` 保存的 Wi-Fi 配置、`kdeglobals` 和 `kwalletrc` 的持久化软链接，以及 `vboxdrv` 和 Lanzaboote 签名 UKI 加密启动 |
| `vm-applications` | 在 Sway 中验证 `libreoffice`、KDE Connect（`kdeconnectd` 等）和 `remmina` 的 Firejail 入口与权限，检查运行中 CLI 的 `bwrap` 隔离、`bat` 的只读访问与 PTY 分页，以及 `adb-server` 用户服务的挂载与状态目录隔离。桌面交互覆盖 Rofi 快捷键、应用中文输入、退出提醒和离线 Dev Container 工作区 |
| `vm-vps` | 调用真实 `prepare.py` 产出节点/Worker/订阅材料，验证两台 `512 MiB` RAM 来宾节点（控制节点 `2048 MiB`）的 BIOS/UEFI 镜像启动、扩容与 swap、Colmena 统一凭据下发与 test/boot/switch、Cloudflare HTTP 回源与双栈防火墙、Docker bridge、跨节点协议转发、多承载出口故障切换、系统 DoT 与 NTS、重启回滚及 Wrangler 沙箱 dry-run 打包 |
| `vm-files` | 双节点设备证书认证与撤销、HTTPS 登录和会话、WebDAV、加密 SMB、随机访问码输入与描述文件交付、OpenSSL 3 证书导出、临时分享及请求日志 |
| `e2e` | 上述六项独立 VM 检查结果的聚合 |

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

`network`、`desktop` 与 `vps` 检查依赖 Nix 构建生成的策略或双输入客户端/服务端二进制夹具，直接通过对应的 `nix build .#checks.x86_64-linux.<name>` 运行；不要求本地命令和 Nix 检查重复执行。SSH 自动注册与会话生命周期之间的集成由桌面 VM 负责；字体匹配和实际 Kitty 渲染各有独立边界。

进程场景在所需能力就绪后开始断言。DNS 夹具在统一时间预算内等待普通入口与 bootstrap 入口的 UDP、TCP 解析应答，并持续检查子进程状态；启动失败、场景异常和正常退出都回收已启动的进程。进程诊断输出到 stderr，成功结果通过 stdout 输出，便于 Nix 检查保存结果并同时显示错误现场。

## 完整验收与计时

配置求值通过后，完整项目验收构建所选 host 的系统，运行领域检查、OCI 缓存与更新候选集成，并执行上述六项 VM 检查。系统构建包含 Home Manager。

```sh
# 使用上一步为所选 host 生成的清单。
nix run ./infra#ci -- build --group private --state "$state"
nix run ./infra#ci -- build --group dependencies --state "$state"
```

只验证 VPS 时，构建 `checks.x86_64-linux.vps` 和 `checks.x86_64-linux.vm-vps.driver`，再执行 `checks.x86_64-linux.vm-vps`。其 bootstrap 镜像和完整系统都使用 `nixpkgs-remote`。测试通过 SSH 操作真实镜像启动的来宾，覆盖部署、重启和回滚。切换代理出口后，测试在已有 TCP 连接上发送新请求并核对应答。

OCI 和更新候选集成需要创建临时 Nix store、registry 与 Git 上游，使用与 Actions 相同的封闭 CI 工具集（通过 `--nixpkgs-input` 选择 `nixpkgs` 或 `nixpkgs-remote`）：

```sh
ci_tools=$(nix build --no-link --print-out-paths ./infra#ci-tools)
env PATH="$ci_tools/bin" PYTHONNOUSERSITE=1 "$ci_tools/bin/python3" -sE -m tests.integration.cache --nixpkgs-input nixpkgs
env PATH="$ci_tools/bin" PYTHONNOUSERSITE=1 "$ci_tools/bin/python3" -sE -m tests.integration.cache --nixpkgs-input nixpkgs-remote
env PATH="$ci_tools/bin" PYTHONNOUSERSITE=1 "$ci_tools/bin/python3" -sE -m tests.integration.updates
```

本机具备 x86_64 Linux KVM 和所需 Nix system features 时，先准备各拆分 VM 的 `.driver` 环境，再控制并发度执行测试（建议传入 `-j 2` 防止多节点 QEMU 套件同时争抢 CPU 与内存）：

```sh
nix build --no-link .#checks.x86_64-linux.vm-network.driver \
  .#checks.x86_64-linux.vm-backup.driver \
  .#checks.x86_64-linux.vm-files.driver \
  .#checks.x86_64-linux.vm-desktop.driver \
  .#checks.x86_64-linux.vm-applications.driver \
  .#checks.x86_64-linux.vm-vps.driver
nix build -j 2 --no-link --print-build-logs .#checks.x86_64-linux.e2e
```

`.driver` 包含测试脚本、客体系统和依赖，构建它不会执行测试场景；部分启动磁盘镜像的制作仍需要 KVM。构建 `vm-*` 结果才执行场景；直接构建 `e2e` 也会先准备缺失依赖。已经存在的成功 derivation 可以复用，应区分本轮执行和缓存命中。所有场景都实际运行成功的 VM 阶段耗时，才是完整重新执行的基线。

CI 的执行分组、资源安排与报告入口见[工作流说明](ci.md)。上面的原生 Nix 命令使用本机配置的资源限制，并行安排不一定与 CI 相同。

OCI 集成使用真实 Nix 构建、原生构建钩子、临时公共缓存、registry 和合成密钥，验证构建期间按 NAR 体积优先流式发布成功产物、检查点排空收尾、部分构建失败时的即时反馈、日志与缓存保留，以及 registry 中断时的发布失败。它同时覆盖认证读取、NAR 下载中断后的构建与发布、诊断日志中的凭据隔离、运行时引用、公共与项目缓存去重、许可筛选、跨缓存的签名和内容恢复及事件计时。清单入口通过实际的求值错误验证逐项结果判定，并按清单核对 VM 结果。上传与构建并发访问 Nix store，执行环境需允许 oranc 正常读取可写目录中的 Nix 数据库。

更新候选集成使用临时 Git 上游和 Nix 生成的 lockfile，验证独立推进包集，以及后一组从前一组候选的新基线开始。网络 VM 另行验证宿主与 Docker 容器通过生产 oranc 服务读取缓存，以及网络和服务重启后的恢复。真实 GHCR 权限由 Actions 运行验证。

## VM 场景的分工

VM 测试驱动通过控制通道发送命令。无需输入的 SSH 探测使用 `ssh -n`，Colmena 调用关闭继承的标准输入；需要传入内容的命令使用自己的管道。远端操作设置与服务期限相符的命令超时，预期失败的场景确认具体退出状态和服务结果。诊断命令使用短超时，原始异常与诊断错误分别报告。

后台调度由[测试配置](../tests/vm/background.nix)按场景安排，配置在启动和重启时一致生效。备份与网络场景准备好数据、仓库和模拟上游后，启动对应的真实 timer 或服务；备份场景将 `site-backup-*-notify` 缩短至秒级轮询以加速补发验证，其余状态刷新保留生产调度。Nix 存储、VPS 发布/证书状态与 Docker 镜像等后台清理由场景控制，供正在运行的任务完成工作。应用场景使用本地壁纸，桌面场景负责健康检查、壁纸定时任务及其会话生命周期。

动态创建的 timer 从调度服务入口控制。异步结果通过对应的操作 ID、消息或状态记录确认，完成记录以原子替换发布。DNS 竞速、备份中断和壁纸下载使用夹具的到达与释放信号：请求进入目标阶段后，再改变网络、停止服务或注销会话。

`vm-applications` 通过 SDDM 登录 Sway，用快捷键操作 Rofi，用 VM 键盘和 Fcitx5 在 Firefox 页面、Kitty、VS Code 编辑器及集成终端输入中文，并在离线 Dev Container 中打开工作区。套件通过桌面、自启和 D-Bus 描述文件核对 Firejail 入口，确认 Remmina 的两份 `.desktop` 文件通过包装器调用 `remmina` 和 `remmina-file-wrapper`。套件在运行中的 `rg`、`fd`、`bat`、`7z`、`sqlite3`、`qrencode` 和 `nix-locate` 进程上检查 `bwrap` 的 user namespace 和可见文件，并在 `TERM=xterm-kitty` 的 PTY 中验证 `bat --paging=always` 分页。桌面用户运行 `adb devices` 时，套件验证 `~/.android` 以 `0700` 权限重建并生成密钥，再通过 `/proc/<pid>/root` 确认 `adb-server.service` 可访问该状态目录，且与 `~/.ssh`、`~/dev`、`/persist` 和 `/run/user/1000` 隔离。

每个应用使用独立的 systemd unit，结束时停止启动 unit、GUI 创建的桌面 scope 和测试容器，再执行下一个应用。单个应用失败完成清理后继续同会话其余独立场景；会话初始化或清理失败时，汇总结果注明当前会话未执行的场景及原因，并写入该套件自身的 `application-results.json`。

应用制品中的 `*-state.json` 和 `*-result.json` 记录启动、调试连接、窗口、工作区及输入阶段，包含运行版本、会话和进程信息。VS Code 的命令行进程和 GUI 分别跟踪；窗口重开进入容器时以实际 GUI 的生命周期为准。Sway 的 `*-windows.json` 保存窗口及显示后端信息。

启动失败和操作失败共用诊断入口。VS Code 的 `vscode-logs/` 保存主进程、窗口、渲染器及扩展日志；`diagnostics/` 按当次执行 ID 保存执行时间段内的用户会话 journal、coredump 元数据和可用堆栈、内核日志及进程状态，覆盖启动 unit 与 GUI scope。页面尚未建立或已经退出时，由 VM 驱动保存桌面截图。失败发生在清理之前，清理开始时间和附加错误单独记录，原始异常保留在结果及控制台日志中。

备份 VM 用一个代表仓库执行完整维护、canary 和恢复；三个仓库仍覆盖独立状态、策略及失败隔离。场景设定时间后验证自动备份的窗口与补跑。进程集成检查负责 Restic 数据和锁的行为，VM 负责 systemd、启动、关机与通知环境。

`vm-network` 在冷启动时加入一条 metric 更低但缺少同族地址的物理默认路由，核对实际选中的接口。离线、缺少 provider 和手动断开时检查 `sing-box.service` 的 `ActiveState=inactive`、`Result=success` 及失败单元列表。断开后再用 NetworkManager 停用并启用链路，直到手动连接才恢复代理流量。

同一网络 VM 通过实际流量检查策略激活失败、重启退避与回滚，覆盖 Tailscale 出口、Docker/Compose、gVisor 通知、NTS 和网络日志隔离。持续流量按连接、阶段和序号核对发送与接收。FakeIP 场景仅凭地址发起 TCP/UDP 连接，区分真实 IP 相同的域名出口，并在服务重启、地址族切换和正常重启后复用映射。断电恢复时重新查询 A/AAAA，验证 Lockdown、连接与出口。见[FakeIP 与异常退出恢复](network.md#fakeip-与异常退出恢复)。

`vm-network` 的 `target` 节点使用开发环境的 Bubblewrap 工具运行 actionlint、DNS 解析与 dnstap 采集、SOCKS 代理连接和 oranc 缓存发布。`vps` 检查执行证书 Worker 单元测试并通过 `wrangler dev --local` 提供订阅 HTTPS 服务。`vm-vps` 在沙箱内运行 `wrangler deploy --dry-run` 验证两个 Worker 的打包与状态持久化。

`desktop` 检查字体匹配和中西文度量。`vm-desktop` 保存真实 Kitty 窗口的截图，供人工核对网格、连字和 emoji。它在重新登录及重启后读取钱包条目，重启后核对 Fcitx5 拼音词库和学习记录的哈希，并通过 `nmcli` 读取保存的 Wi-Fi 配置。物理显示器上的清晰度和缩放在设备上确认。

GUI 场景共用[公共桌面驱动辅助代码](../infra/testing/gui.py)与 [Playwright CDP 辅助代码](../infra/testing/vscode_cdp.py)。交互期间使用桌面原生的闲置控制，测试自动锁屏时恢复生产调度。中文输入先确认窗口、控件焦点和 Fcitx 的拼音激活状态，再通过 VM 键盘输入。Qt、网页和 Electron 控件报告预编辑与提交状态；终端以实际读取到的内容确认提交。收到预期中文后，驱动才关闭输入法并继续保存或执行命令。登录和解锁等待当前 greeter 的密码焦点或锁屏程序的就绪信号。

每次输入共用一个单调时钟期限，保留阶段、耗时和应用观察到的状态。OCR 保留识别出的文本行，再合并同一基线的片段；命中和失败都保留截图与识别记录。失败采集分别执行 journal、状态和截图，各自有时间上限；采集和关机错误附在原始失败之后。

涉及调度和输入时序的改动，可以用 [CPU 竞争配置](../tests/vm/cpu-pressure.nix)运行同一场景：

```sh
nix build --no-link --print-build-logs --impure --expr '
  let
    project = builtins.getFlake ("git+file://" + toString ./.);
    test = project.checks.x86_64-linux.vm-applications;
  in import ./tests/vm/cpu-pressure.nix { inherit test; pkgs = test.config.hostPkgs; }
'
```

将 `vm-applications` 换成所需场景。测试和负载进程共用至多四个 CPU，每个 CPU 配置一半时间的竞争负载，测试的总期限相应延长。输出中的 `cpu-pressure.json` 记录实际 CPU 集合、耗时和退出状态。普通执行和竞争执行分别保留结果，复验时核对本轮 VM 启动记录。

原生 VM 驱动将日志和截图写入测试输出，CI 将这些证据收入[诊断制品](ci.md)。本地无 KVM 时可通过 `nix run github:hellodword/agents-misc#vm-test-submit` 将本地求值的测试 derivation 提交至已就绪的远端执行器。

## 验证边界

静态检查、进程集成和 VM 通过，不能代替物理显示器、GPU、无线硬件、真实钱包与服务商的验收。物理启动及恢复约定由具体 host 记录。

文件服务 VM 验证浏览器导航交付的描述文件、响应类型，以及其中设备身份的认证与撤销。Safari 将描述文件交给“设置”安装的提示和流程在 iOS 上确认。

失败后先根据日志判断是配置、场景还是执行环境的问题，再决定重跑范围，并保留定位问题需要的证据。
