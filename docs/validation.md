# 开发与验证

验证分为配置求值、产物构建和行为测试，使用 `flake.lock` 中的依赖和合成测试资料。检查定义集中在 [nix/checks.nix](../nix/checks.nix)。

## 开发环境

在持久化的 `~/dev/workspace/` 下使用仓库，按任务选择环境：

```sh
nix develop .#laptop  # 桌面、网络与备份开发、配置求值及静态检查
nix develop .#vps     # 准备 VPS 材料、构建、Colmena 部署和 Worker 发布
```

交互 shell、Nix、Colmena、SSH、SOPS 和项目 Python 脚本以当前用户直接运行。Colmena 沿用 host 的 Nix 与 SSH 配置、用户状态和 SSH agent。下面的命令由 Bubblewrap 包装，仍使用原生命令名和参数；文件访问范围集中声明在 [dev-tools.nix](../nix/dev-tools.nix)。联网工具共用 host 网络，沿用 DNS、代理和 Lockdown。

| 工具 | 可访问的工作资料与持久状态 | 网络 |
| --- | --- | --- |
| actionlint、其调用的 ShellCheck | 只读项目源码 | 隔离 |
| sing-box、dnsdist、dnsproxy、go-dnscollector | 只读源码，读写 `tmp/devtools/network/` | host 网络 |
| oranc | 只读源码，读写 `tmp/devtools/cache/` 和 Nix 数据库，使用 Nix store、daemon 与缓存配置 | host 网络 |
| Wrangler | 只读当前 Worker 目录，读写项目根 `.wrangler/` 登录状态 | host 网络 |

每个沙箱工具都有 `tmp/.cache/nixos-config-tools/<工具>/`，其中 `cache/` 和 `logs/` 保存缓存与日志，`tmp/` 保存每次运行的临时文件。正常退出即清理本次临时目录；再次调用时，systemd-tmpfiles 清理一天前遗留的临时文件及三十天未使用的缓存、日志。运行中的目录通过文件锁保留。沙箱在挂载仓库源码后自动遮蔽宿主机主目录、SSH agent 以及仓库下的 `tmp/`、`.wrangler/`、`.config/`、`.secrets/`、`.codex/` 与根级 `keys.txt`/`*.key` 等敏感路径，按白名单单独开放工具所需可写目录，并支持在任意工作区检出目录（含临时挂载目录）及 `tmp/` 子目录内直接执行命令。Wrangler 同时识别 `wrangler.{json,jsonc,toml}` 且不在干净源码目录遗留空状态目录。

开发 shell 将辅助工具的 `XDG_CACHE_HOME` 和 `TMPDIR` 放在同一根目录的 `shell/` 下，Go 使用独立子目录。

项目位于持久工作区时，这些目录跨注销、重启保留，磁盘空间由所在文件系统提供。Nix 继续使用已有的持久缓存，daemon 构建使用系统配置的临时目录。沙箱保留 host 的 Unix 文件权限；例如 oranc 发布仍需要当前用户具备 Nix 数据库目录的访问权限。

测试代理时，将所需配置放入专用目录，再运行原生命令：

```sh
install -d -m 700 tmp/devtools/network
# 将本轮需要的 sing-box 配置保存为 tmp/devtools/network/config.json。
cd tmp/devtools/network
sing-box check -c config.json
sing-box run -c config.json
```

该目录供网络工具共同读写。Wrangler 的登录与发布流程见 [VPS 维护](vps.md#4-发布与验证-workers)。需要隔离的工具通过同一包装器声明正常功能所需的文件、网络和凭据权限。

## 基础检查

先检查源码和工作流：

```sh
nix build --no-link --print-build-logs .#checks.x86_64-linux.lint
```

该入口覆盖 Nix 格式、Actions、ShellCheck、`gofmt` Go 格式检查、`ruff` Python 静态检查（含闭包变量捕获与冗余 `noqa`）、`node --check` JS/MJS 语法校验，以及 JSON、TOML、YAML 的解析检查。CI 在配置缓存代理后、构建执行组前运行同一检查。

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
| `backup` | 文件选取、持久状态、调度、通知；真实 Restic 备份和恢复、独立策略、中断、锁与损坏检测 |
| `vps` | 分别使用 laptop 客户端和 VPS 服务端的真实 Trojan/Hysteria2 认证、订阅授权与换钥、出口 DNS 并发应答与缓存隔离、原生客户端配置、Wrangler HTTPS 交付与客户端识别、证书 Worker 边界 |
| `identity` | 公钥推导、已有身份自动注册、SSH 签名、Git 验签，以及换钥期间新旧身份共存 |
| `network` | 配置组合、出口选择；真实 DNS/DoT/DoH 与代理进程、FakeIP 域名恢复和记录类型、远程规则更新及离线缓存、日志和故障 |
| `desktop` | 字体匹配和混排、原生 Sway 配置与会话包装器，以及网络规则通知的确认流程 |
| `configuration-*` | 覆盖 `full`、`laptop2`（真实主机配置求值）、`headless`（含纯无头禁用 Home Manager 校验）、`network-off`、`dns-and-sing-box`、`sway` 六类架构契约与持久化目录属主校验；`configuration-full` 同时构建凭据绑定产物 |
| `git-backup` | 临时 Git 仓库中的本地备份与远端推送 |
| `vm-network-dns` | 独立 DNS 与显式代理拓扑（`dnsOnly`、`dnsProxy`）、开发工具 Bubblewrap 沙箱工作流、Docker/Compose 网桥连通、`oranc`/`harmonia` 宿主缓存读取及 gVisor 通知投递 |
| `vm-network` | 完整 `base.nix`（`sudo-rs`、`io_uring_disabled = 1`、`sops-nix`）与 `lockdown + purposeRouting + tailscale + chronyd`（NTS）下的网络切换、规则下载与确认应用、失败与重启恢复、持续双栈流量、DNS、容器和日志隔离 |
| `vm-backup` | 完整 `base.nix` 底座下的实际窗口触发、独立仓库、中断和有界关机、重启恢复、陈旧锁恢复、gVisor 通知与补发 |
| `vm-desktop-sway` | Sway Wayland 会话登录、注销、原生 `swaylock`/`swayidle` 锁屏与空闲抑制、钱包、本机 HTTPS 壁纸服务、输入法与显示状态、配置内核 `vboxdrv` 模块加载及 Lanzaboote UKI 签名加密启动恢复 |
| `vm-desktop-plasma` | Plasma Wayland 会话登录、注销、原生 KScreenLocker 锁屏、钱包、输入法、剪贴板与会话清理 |
| `vm-applications-sway` | Sway 会话中的 Firejail 沙箱隔离与启动校验、Rofi 快捷键、真实应用中文输入、退出提醒及完整离线 DevContainer 工作区流程 |
| `vm-applications-plasma` | Plasma 会话中的 Firejail 沙箱隔离与启动校验、真实应用中文输入、本地工作区与退出提醒 |
| `vm-vps` | 调用真实 `prepare.py` 产出节点/Worker/订阅材料，验证两台 `512 MiB` RAM 来宾节点（控制节点 `2048 MiB`）的 BIOS/UEFI 镜像启动、扩容与 swap、Colmena 统一凭据下发与 test/boot/switch、Cloudflare HTTP 回源与双栈防火墙、Docker bridge、跨节点协议转发、多承载出口故障切换、系统 DoT 与 NTS、重启回滚及 Wrangler 沙箱 dry-run 打包 |
| `vm-files` | 双节点设备证书认证与撤销、HTTPS 登录和会话、WebDAV、加密 SMB、随机访问码输入与描述文件交付、OpenSSL 3 证书导出、临时分享及请求日志 |
| `e2e` | 上述九项独立 VM 检查结果的聚合 |

例如，身份脚本的修改先运行：

```sh
nix build --no-link .#checks.x86_64-linux.identity
```

需要更快反馈时，可在开发环境运行不依赖 Nix 生成夹具的单元测试与进程场景：

```sh
nix develop .#laptop --command python3 -sE -m unittest tests.unit.test_backup tests.unit.test_network -v
nix develop .#laptop --command python3 -sE -m tests.integration.backup -v
nix develop .#laptop --command python3 -sE -m unittest tests.integration.secrets -v
```

`network`、`desktop` 与 `vps` 检查依赖 Nix 构建生成的策略或双输入客户端/服务端二进制夹具，直接通过对应的 `nix build .#checks.x86_64-linux.<name>` 运行；不要求本地命令和 Nix 检查重复执行。SSH 自动注册与会话生命周期之间的集成由桌面 VM 负责；字体匹配和实际 Kitty 渲染各有独立边界。

进程场景在所需能力就绪后开始断言。DNS 夹具在统一时间预算内等待普通入口与 bootstrap 入口的 UDP、TCP 解析应答，并持续检查子进程状态；启动失败、场景异常和正常退出都回收已启动的进程。进程诊断输出到 stderr，成功结果通过 stdout 输出，便于 Nix 检查保存结果并同时显示错误现场。

## 完整验收与计时

配置求值通过后，完整项目验收继续执行所选 host 的系统构建、领域检查、OCI 缓存与更新候选集成，以及上述九项 VM 场景。Home Manager 是系统构建的依赖，不单独构建。

```sh
# 使用上一步为所选 host 生成的清单。
nix run ./infra#ci -- build --group private --state "$state"
nix run ./infra#ci -- build --group dependencies --state "$state"
```

只验证 VPS 时，构建 `checks.x86_64-linux.vps` 和 `checks.x86_64-linux.vm-vps.driver`，再执行 `checks.x86_64-linux.vm-vps`。其 bootstrap 镜像和完整系统都使用 `nixpkgs-remote`；测试通过 SSH 操作真实镜像启动的来宾，覆盖部署、重启和回滚。

OCI 和更新候选集成需要创建临时 Nix store、registry 与 Git 上游，使用与 Actions 相同的封闭 CI 工具集（通过 `--nixpkgs-input` 选择 `nixpkgs` 或 `nixpkgs-remote`）：

```sh
ci_tools=$(nix build --no-link --print-out-paths ./infra#ci-tools)
env PATH="$ci_tools/bin" PYTHONNOUSERSITE=1 "$ci_tools/bin/python3" -sE -m tests.integration.cache --nixpkgs-input nixpkgs
env PATH="$ci_tools/bin" PYTHONNOUSERSITE=1 "$ci_tools/bin/python3" -sE -m tests.integration.cache --nixpkgs-input nixpkgs-remote
env PATH="$ci_tools/bin" PYTHONNOUSERSITE=1 "$ci_tools/bin/python3" -sE -m tests.integration.updates
```

本机具备 x86_64 Linux KVM 和所需 Nix system features 时，先准备各拆分 VM 的 `.driver` 环境，再控制并发度执行测试（建议传入 `-j 2` 防止多节点 QEMU 套件同时争抢 CPU 与内存）：

```sh
nix build --no-link .#checks.x86_64-linux.vm-network-dns.driver \
  .#checks.x86_64-linux.vm-network.driver \
  .#checks.x86_64-linux.vm-desktop-sway.driver .#checks.x86_64-linux.vm-desktop-plasma.driver \
  .#checks.x86_64-linux.vm-applications-sway.driver .#checks.x86_64-linux.vm-applications-plasma.driver \
  .#checks.x86_64-linux.vm-backup.driver .#checks.x86_64-linux.vm-files.driver \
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

`vm-applications-sway` 与 `vm-applications-plasma` 分别在 SDDM 登录后的对应真实 Wayland 会话中独立运行。两个套件均验证 Firefox 页面与拼音输入、Kitty，以及 VS Code 编辑器和终端的中文输入；`vm-applications-sway` 另外通过快捷键操作 Rofi 并执行完整离线 DevContainer 工作区，`vm-applications-plasma` 使用本地工作区。输入经过 VM 键盘与 Fcitx，不用直接写入控件代替中文输入验证。

每个应用使用独立的 systemd unit，结束时停止启动 unit、GUI 创建的桌面 scope 和测试容器，再执行下一个应用。单个应用失败完成清理后继续同会话其余独立场景；会话初始化或清理失败时，汇总结果注明当前会话未执行的场景及原因，并写入该套件自身的 `application-results.json`。

应用制品中的 `*-state.json` 和 `*-result.json` 记录启动、调试连接、窗口、工作区及输入阶段，包含运行版本、会话和进程信息。VS Code 的命令行进程和 GUI 分别跟踪；窗口重开进入容器时以实际 GUI 的生命周期为准。Sway 的 `*-windows.json` 保存窗口及显示后端信息。

启动失败和操作失败共用诊断入口。VS Code 的 `vscode-logs/` 保存主进程、窗口、渲染器及扩展日志；`diagnostics/` 按当次执行 ID 保存执行时间段内的用户会话 journal、coredump 元数据和可用堆栈、内核日志及进程状态，覆盖启动 unit 与 GUI scope。页面尚未建立或已经退出时，由 VM 驱动保存桌面截图。失败发生在清理之前，清理开始时间和附加错误单独记录，原始异常保留在结果及控制台日志中。

备份 VM 用一个代表仓库执行完整维护、canary 和恢复；三个仓库仍覆盖独立状态、策略及失败隔离。场景设定时间后验证自动备份的窗口与补跑。进程集成检查负责 Restic 数据和锁的行为，VM 负责 systemd、启动、关机与通知环境。

网络 VM 拆分为 `vm-network-dns` 与 `vm-network` 两个独立套件，观察实际流量和服务状态，覆盖激活失败、重启退避和回滚。持续流量记录发送进程、连接、阶段和序号；每次状态切换分别确认发送进展与目标收到的流量。VPS 路径选择使用同一条 TCP 连接，在切换确认后发送新的请求并等待应答。FakeIP 场景通过仅携带地址的 TCP/UDP 验证同 IP 域名的不同出口，并在服务重启、地址族切换和正常系统重启后复用映射。突然断电后的场景验证 Lockdown、策略恢复，以及重新查询 A/AAAA 后的连接与出口；限制与恢复方法见[异常退出后的恢复](network.md#fakeip-与异常退出恢复)。

开发工具的隔离策略与开发环境共用。`vm-network-dns` 运行 Actionlint、DNS 解析与采集、代理连接和 oranc 发布；`checks.vps` 在本地运行证书 Worker 单元测试与 `wrangler dev --local` 订阅 HTTPS 服务，`vm-vps` 在沙箱内运行 `wrangler deploy --dry-run` 验证两个 Worker 的隔离打包与状态持久化。

字体匹配与中西文度量由 `desktop` 检查验证；`vm-desktop-sway` 与 `vm-desktop-plasma` 保存真实 Kitty 窗口的截图，供人工核对网格、连字和 emoji 显示。钱包存取在登录、重新登录和重启后验证。物理显示器上的清晰度和缩放需在设备上确认。

GUI 场景共用[公共桌面驱动辅助代码](../infra/testing/gui.py)与 [Playwright CDP 辅助代码](../infra/testing/vscode_cdp.py)。交互期间使用桌面原生的闲置控制，测试自动锁屏时恢复生产调度。中文输入先确认窗口、控件焦点和 Fcitx 的拼音激活状态，再通过 VM 键盘输入。Qt、网页和 Electron 控件报告预编辑与提交状态；终端以实际读取到的内容确认提交。收到预期中文后，驱动才关闭输入法并继续保存或执行命令。登录和解锁等待当前 greeter 的密码焦点或锁屏程序的就绪信号。

每次输入共用一个单调时钟期限，保留阶段、耗时和应用观察到的状态。OCR 保留识别出的文本行，再合并同一基线的片段；命中和失败都保留截图与识别记录。失败采集分别执行 journal、状态和截图，各自有时间上限；采集和关机错误附在原始失败之后。

涉及调度和输入时序的改动，可以用 [CPU 竞争配置](../tests/vm/cpu-pressure.nix)运行同一场景：

```sh
nix build --no-link --print-build-logs --impure --expr '
  let
    project = builtins.getFlake ("git+file://" + toString ./.);
    test = project.checks.x86_64-linux.vm-applications-sway;
  in import ./tests/vm/cpu-pressure.nix { inherit test; pkgs = test.config.hostPkgs; }
'
```

将 `vm-applications-sway` 换成所需场景。测试和负载进程共用至多四个 CPU，每个 CPU 配置一半时间的竞争负载，测试的总期限相应延长。输出中的 `cpu-pressure.json` 记录实际 CPU 集合、耗时和退出状态。普通执行和竞争执行分别保留结果；再次验证时确认本轮实际启动了 VM。

原生 VM 驱动将日志和截图写入测试输出，CI 将这些证据收入[诊断制品](ci.md)。本地无 KVM 时可通过 `nix run github:hellodword/agents-misc#vm-test-submit` 将本地求值的测试 derivation 提交至已就绪的远端执行器。

## 验证边界

静态检查、进程集成和 VM 通过，不能代替物理显示器、GPU、无线硬件、真实钱包与服务商的验收。物理启动及恢复约定由具体 host 记录。

文件服务 VM 验证浏览器导航交付的描述文件、响应类型，以及其中设备身份的认证与撤销。Safari 将描述文件交给“设置”安装的提示和流程在 iOS 上确认。

失败后先根据日志判断是配置、场景还是执行环境的问题，再决定重跑范围，并保留定位问题需要的证据。
