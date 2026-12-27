# 开发与验证

验证分为配置求值、产物构建和行为测试，使用 `flake.lock` 中的依赖和合成测试资料。检查定义集中在 [nix/checks.nix](../nix/checks.nix)，CI 作用域与执行分组声明在 [nix/ci.nix](../nix/ci.nix)。

## 开发环境

在持久化的 `~/dev/workspace/` 下使用仓库，按任务选择开发环境。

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
| `dnsdist` | `laptop` | 与 `sing-box` 共用 `tmp/devtools/network/` | 宿主 |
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

本地先用严格模式检查源码和工作流。

```sh
nix build --no-link --print-build-logs .#checks.x86_64-linux.lint
```

[lint](../nix/lint.nix) 检查 Nix、Go 格式，运行 `actionlint`、ShellCheck 和 Ruff，并解析 Bash、Python、JS/MJS、JSON、TOML 和 YAML。只有[升级候选](ci.md#工作流入口)允许格式差异和一般静态检查问题记为告警。源码解析失败、`actionlint` 失败和检查工具异常都会阻止升级。

## 配置求值

修改共享 Nix 模块、系统组合或 flake 输出后，用 `nix flake check --no-build` 检查输出求值和模块断言。`nix-ci explain` 列出作用域、VM 分组及更新通道。[清单求值](../infra/ci/evaluate.py) 通过 `nix-eval-jobs` 逐项写入 `evaluation.jsonl`，全部成功后生成 `manifest.json`，供构建、VM 规划与缓存发布使用。

VPS 模块或仅 `remote` 通道的输入改动验证 `remote` 作用域，laptop 改动验证 `laptop` 作用域。共享入口验证两组。每次变更后用新状态目录重新求值。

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

本地严格验收可运行 `nix run ./infra#ci -- verify --project-dir . --scope laptop` 或改用 `--scope remote`。没有 KVM 时可用 `--skip-vms` 检查求值与可运行的非 VM 构建组。

## 检查入口

| 检查 | 负责验证 |
| --- | --- |
| `lint` | 源码格式、静态检查、工作流及配置文件语法，见[基础检查](#基础检查) |
| `sandbox` | Bubblewrap 的 namespace、挂载、凭据遮蔽与信号转发，`wp_security_context_v1` Wayland 安全上下文、`xdg-dbus-proxy` 总线过滤、一次性密封 `memfd` 环境变量注入、私有 `xwayland-satellite` 与单文件只读挂载原语，`nix/dev-tools.nix`（`actionlint`、`sing-box`、`oranc`、`nixfmt`）工具沙箱执行，PTY 中的 Bash 提示符、`bw-unlock` 非导出会话隔离与 `bat` `ro-full` 只读视图和分页，`adb-server` 监听与客户端包装，Restic 宿主 PID 与缓存，Colmena SSH 访问，以及全部生产桌面与 CLI 沙箱包的包装器、D-Bus 规则、`.desktop`、自启屏蔽与用户服务入口校验 |
| `backup` | 文件选取、持久状态、调度、通知、真实 Restic 增量备份的父快照与文件复用、恢复、独立策略、中断、锁与损坏检测 |
| `vps` | 分别使用 laptop 客户端和 VPS 服务端的真实 Trojan/Hysteria2 认证、订阅授权与换钥、出口 DNS 并发应答与缓存隔离、原生客户端配置、Wrangler HTTPS 交付与客户端识别、证书 Worker 边界 |
| `identity` | 公钥推导、已有身份自动注册、SSH 签名、Git 验签，以及换钥期间新旧身份共存 |
| `network` | 物理链路探测、早启动闭锁门禁与策略锁、本地规则集优先级和用途出口选择。运行真实的 `dnsdist` 和 `sing-box`，验证四端口前置分流、跨服务商 DoH/DoT 顺序回退与缓存复用、`alloc-in` FakeIP 分配与排除列表恢复，以及 `net` CLI 状态与追踪契约 |
| `desktop` | 用 Fontconfig 和 Pango 验证简体中文字形匹配及中西文混排，在无头会话下用 `sway --validate` 校验 Home Manager 生成的 Sway 配置，验证壁纸的 HTTPS 下载、图像解码、轮换和调度，并用受控时钟验证 VS Code 重开 Dev Container 时的触发、容器启动和远端连接期限 |
| `configuration-*` | 四个场景的服务、会话、存储和持久目录属主契约。`full` 检查完整合成系统、SOPS 凭据清单与钱包 PAM unit，`laptop2` 求值真实主机，`headless` 关闭桌面、应用和生产力工具并核对最小系统默认关闭 Home Manager，`network-off` 强制关闭 `site.network.enable` |
| `git-backup` | 临时 Git 仓库中的本地备份、远端推送和 `git signing` 在有无签名密钥配置时的仓库级开关行为 |
| `e2e` | 构建全部 VM 检查结果，分工见下文 |

升级时，[配置检查](../tests/configuration.nix)只对两个合成组合的特定差异告警。`configuration-headless` 涵盖显示管理器、浏览器、Sway 会话和最小系统的 Home Manager 默认值。`configuration-network-off` 涵盖 DNS、Mullvad 和代理的启用状态。两个组合都须成功求值系统 derivation。NixOS 断言、用户与组、UID/GID 和持久目录属主始终严格。

[壁纸测试](../tests/integration/desktop.py) 用本地 HTTPS 服务提供合成图片。订阅地址和待下载的图片地址都须使用 HTTPS。`fullstartdate` 须为 12 至 14 位数字，文件名为该值加 `.jpg`。单张图片下载超过 32 MiB 或读取分块时超过 30 秒期限都须拒绝。图片写入临时文件，完整解码后才原子移入 `~/Pictures/wallpaper/`。已有同名文件会跳过下载，流程不校验内容哈希。

测试用 HTTP 地址、非法日期和损坏图片验证已有文件与当前选择不变。中断测试先观察到 `.bing-*.part` 和运行状态，再发送 SIGTERM，确认目标文件未生成。升级时调度、刷新状态、轮换或显示差异可告警，下载与解码安全检查仍独立执行。

`sandbox` 在 PTY 中加载 Home Manager 生成的 Bash 初始化脚本，分别验证 Kitty 和 VTE 的命令标记与目录上报。检查覆盖[提示符](desktop.md#bash-提示符)和已有钩子的退出状态、管道、命令耗时、空行、时钟回退和重复加载。临时 Git 工作树用于验证初始分支、detached HEAD 和本地备份目录的变化，同时检查路径和分支名按字面显示，Git 查询和 zoxide 收不到 Bitwarden 会话 token。

修改身份脚本时先构建 `identity` 检查。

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

`network`、`desktop`、`sandbox` 与 `vps` 依赖 Nix 生成的策略、合成包目录或两套输入的客户端与服务端。直接构建 `.#checks.x86_64-linux.<name>` 即可。

[DNS 夹具](../tests/fixtures/dns_stack.py) 在同一个 30 秒期限内等待 `dnsdist` 控制端口与客户端策略口、真实解析口、bootstrap 口全部就绪。普通入口与 bootstrap 入口都要通过 UDP、TCP 返回成功且非空的应答。启动及场景结束时核对子进程状态，失败时将日志写到 stderr，退出时回收进程。

故障转移测试验证按跨服务商 DoH -> DoT 顺序同请求切备重试：首选上游超时或返回 `SERVFAIL` 时在单次查询内自动切至下一健康上游并保持 `/0`（或自定义策略组）ECS 前缀与共享缓存键，`NXDOMAIN` 和 `NODATA` 直接作为有效结果返回，全部尝试失败时返回 `SERVFAIL`。分流检查核对 DNS 上游实际看到的来源和 SOCKS 出口收到的目标。PCDN 和仅 IPv4 模式下的 IPv6 目标须在 SOCKS CONNECT 时被明确拒绝，代理出口收不到对应请求。`blocked.test` 及其子域须在 CONNECT 成功并发出 HTTP 请求后零字节断开，且直连源站和代理出口都收不到对应请求。连接中断或响应截断不能单独证明策略生效。

## 完整验收与计时

配置求值通过后，完整项目验收构建所选作用域的系统与开发 shell，运行领域检查、OCI 缓存与多通道更新候选集成，并执行对应作用域的 VM 检查。系统构建包含 Home Manager。

```sh
# 使用上一步为 laptop 作用域生成的清单依次构建全部非 VM 执行组（private、dependencies 与 drivers，含受限私有产物、系统、开发 shell、领域检查及各 VM .driver）。
nix run ./infra#ci -- run-groups --mode non-vm --state "$state"
```

缓存与更新候选集成使用临时 registry、合成签名密钥和本地 Git 上游。以下命令使用 Actions 的 CI 工具集，以严格模式分别验证两套包集和更新流程。

```sh
ci_tools=$(nix build --no-link --print-out-paths ./infra#ci-tools)
env PATH="$ci_tools/bin" PYTHONNOUSERSITE=1 "$ci_tools/bin/python3" -sE -m tests.integration.cache --nixpkgs-input nixpkgs
env PATH="$ci_tools/bin" PYTHONNOUSERSITE=1 "$ci_tools/bin/python3" -sE -m tests.integration.cache --nixpkgs-input nixpkgs-remote
env PATH="$ci_tools/bin" PYTHONNOUSERSITE=1 "$ci_tools/bin/python3" -sE -m tests.integration.updates
```

本机具备 x86_64 Linux KVM 和所需 Nix system features 时，可运行单个场景或构建 `e2e`。并行构建多个场景时用 `-j` 控制 CPU 与内存占用。

```sh
nix build --no-link --print-build-logs .#checks.x86_64-linux.vm-network-local
nix build -j 2 --no-link --print-build-logs .#checks.x86_64-linux.e2e
```

在单场景名称后追加 `.driver` 只准备脚本、来宾系统和依赖，制作部分启动磁盘镜像仍需要 KVM。构建 `vm-*` 或 `e2e` 才要求场景结果。在 CI 的 `timings.jsonl` 中查看 `source`，只有 `executed` 表示本次执行。`local reuse`、`concurrent reuse` 和 `cache restored` 的耗时不能用作重跑基线。

复现升级作业时，下载对应通道的[构建诊断制品](ci.md#故障定位与制品命名)。将 `artifact` 设为解压根目录的绝对路径，将 `candidate` 设为该次 Actions 构建记录中的候选提交。用包含基线提交的独立干净克隆执行 `update apply`，校验 bundle、候选和父提交，并以 detached HEAD 检出候选。以下以 laptop 的 `desktop` 为例。

```sh
nix run ./infra#ci -- update apply --project-dir . \
  --state "${artifact:?}/update" --expected-head "${candidate:?}" &&
out=$(nix build --no-link --print-build-logs --print-out-paths \
  .#lib.ci.upgradeScopes.laptop.jobs.desktop) &&
cat "$out/upgrade-result.json"
```

按 `manifest.json` 中的作用域和作业名替换 `laptop.jobs.desktop`。只有声明告警的检查才写入该文件。核对 `job`、`required` 和 `warnings`，必过项通过且没有告警时应看到 `"required": "passed"` 和 `"warnings": []`。严格复验用 `.#checks.x86_64-linux.desktop`。单项复现只验证该作业，完整候选仍须通过[三阶段验收](ci.md#三阶段分布式流水线与容器隔离)。

缓存集成验证签名恢复、许可和引用排除、下载中断后的本地构建、并发复用和分阶段交接。合成 VM 结果分别经签名缓存恢复和本地复用，核对告警保留及缺少必过证据时的拒绝行为。`vm-network-local` 另验宿主与 Docker 通过 `oranc` 和 `harmonia` 读取缓存。真实 GHCR 权限由 Actions 验证。

更新集成验证各通道的输入归属、bundle 交接、过期候选拒绝与重复合并。升级时，在线规则检查先用本地合成规则确认客户端能编译、反编译和处理正则。截断响应留下的可解析片段不能作为成功结果。本地工具或文件读写异常会阻止升级。

## VM 场景的分工

VM 测试驱动通过控制通道发送命令。无需输入的 SSH 探测使用 `ssh -n`，Colmena 调用关闭继承的标准输入。需要传入内容的命令使用自己的管道。远端操作设置与服务期限相符的命令超时，预期失败的场景确认具体退出状态和服务结果。诊断命令使用短超时，原始异常与诊断错误分别报告。

后台调度由[测试配置](../tests/vm/background.nix)按场景安排，配置在启动和重启时一致生效。备份与网络场景准备好数据、仓库和模拟上游后，启动对应的真实 timer 或服务。备份场景将 `site-backup-*-notify` 缩短至秒级轮询以加速补发验证，其余状态刷新保留生产调度。Nix 存储、VPS 发布/证书状态与 Docker 镜像等后台清理由场景控制，供正在运行的任务完成工作。`vm-sway` 与 `vm-boot-persist` 使用确定性本地壁纸并延迟自动壁纸下载定时器，HTTPS 壁纸状态机与桌面应用 Bubblewrap 静态入口契约分别由非 VM 检查 `desktop` 与 `sandbox` 验证。

`vm-backup` 和 `vm-network-local` 共用[通知就绪探针](../tests/vm/notifications.py)。`sender` 通过 `/run/site-notifications/send.sock` 提交空对象，确认 Apprise API 返回 400，再从 `site-apprise` 容器请求 Bark 的 `/healthz`，确认返回 200 和 `ok`。等待期间只重复这两项探测，超时报告组件和最后一次观察。就绪后每条消息只调用一次 CLI，客户端按退避策略最多尝试三次。备份场景逐次核对模拟上游收到的负载、响应状态和客户端报告的投递次数。

[VM 清单](../nix/vm-checks.nix) 列出每个场景的升级告警范围。CI 分组可用 `nix run ./infra#ci -- explain` 查看。

- `vm-network-local` 验证单机 Lockdown 启停、宿主与容器的本地访问、DNS 和 FakeIP 路由、配置热更新及故障恢复。重启与断电场景覆盖 [FakeIP 持久化和重新解析](network.md#fakeip-与异常退出恢复)。
- `vm-network-overlay` 验证 Tailnet 注册、NAT 直连与 DERP 回退、双栈 Exit Node、IPv6 模式切换及跨节点链路恢复。升级时直连退回预期 DERP 可告警，错误路径或对端不可达仍失败。
- `vm-boot-persist` 验证与裸机一致的 `tmpfs` 根 + LUKS2/Btrfs `/persist` 拓扑、一次性预置 SOPS 私钥跨重启解密、OVMF Secure Boot 密钥注册与强制验签、LUKS2 图形解锁，以及输入法、身份、Wi-Fi 和桌面设置在重启后的持久化。
- `vm-sway` 验证桌面登录、布局、锁屏与交互、受限 `site-wallpaper-fetch.service` HTTPS 壁纸拉取与轮换，以及桌面与 CLI Bubblewrap 沙箱在真实内核中的隔离、ADB 服务边界和 Firefox 输入。场景证据位于 `sway-artifacts-*`。
- `vm-backup` 等上传被截住且仓库锁已创建，再停止服务或关机。按任务 ID 核对中断记录和上次成功结果，重启后恢复并逐字节比对文件。通知补发须同时有本地投递记录和上游按仓库、操作、结果匹配的成功回执。
- `vm-files` 验证 HTTPS 会话、WebDAV、加密 SMB 和临时分享。错误访问码须返回 403 且不发放会话。NSS 导入或选证出现允许的告警时，浏览器显式加载同一份 PKCS#12 身份继续登录。撤销前确认连接已建立，撤销后核对连接关闭、旧证书返回 403 和其他授权访问仍可用。
- `vm-vps` 使用 `nixpkgs-remote` 构建 bootstrap 镜像和完整系统，经 SSH 验证部署、重启、回滚、双栈 HAProxy `:443` 接入、在线证书热轮换与异常服务自动恢复及出口切换。Worker 打包通过 Wrangler 沙箱 dry-run 验证，进程检查 `vps` 负责订阅协议与证书 Worker。

VM 套件聚焦系统模块、持久拓扑、网络控制面与核心服务的端到端契约；`devc` 等个人轻量命令行启动包装器按维护策略仅保留静态语法检查，不单独维护自动化测试套件。

### 网络阻断与恢复

常规 `network` 检查在读取拓扑后、写入路由或 IPv6 网关地址前移除网桥，核对其他网桥的路由和错误处理。`vm-network-local` 在 Docker 清理未使用的网桥前后核对 `site-container-network.service` 的运行状态、实例和重启次数，并验证普通容器和 Compose 的本地及对外通信。

`vm-network-local` 在首启、启动通知网络和重启 Docker 后分别验证 Bark 投递。后两次从对应命令返回时立即开始探测，两项探针共用单调时钟计时的 180 秒、90 秒期限，发送另限 180 秒、120 秒。每次成功都须在模拟 APNs 的新增记录中看到指定出口 `192.168.1.20`、对应消息和 HTTP 200。仅恢复时客户端三次尝试后仍无 HTTP 响应或返回 424，且从指定出口独立请求模拟上游只产生一条成功的 `/fixture-health` 记录，升级检查才可告警。就绪超时、发送返回 503 或接收证据不符均失败。常规 `network` 检查用模拟时钟验证就绪、单次发送和告警条件。

`vm-network-local` 分别验证 `tailscaled` 被 `SIGKILL` 终止和正常停止后的首次用户调用。两次操作前都确认服务运行、主进程存活且 `tailscale0` 存在。确认各自的退出状态后立即调用一次 `bark`，不等待通知服务就绪，只有客户端自身会重试。两次使用不同消息，各自核对调用后模拟 APNs 新增的接收记录。两种状态下还会核对宿主、普通容器和 Compose 的 DNS 和出口，并检查宿主的持续 TCP、UDP 通信。

`vm-network-local` 在策略切换前后核对 `site-dns` 主进程和实际解析，并通过 `net trace`、`net dns` 与 `net logs` 验证规则溯源、上游池状态和默认 journal / Mullvad 轮转日志。策略激活失败还须检查 `/run/site-network-policy/last-error.json` 及 `current` 指向的配置和凭据。

两套网络 VM 从开机起持续发送 TCP 和 UDP 探针。每次启动都有独立的发送实例，首次请求应用 provider 前必须保持阻断。经 Exit Node 出网的探针在验证路由可用后加入。每条送达记录都要匹配送出时的实例、阶段、流和授权出口。

本机和 Exit Node 的普通应用只有在发送和接收时都允许 IPv6，才能通过 IPv6 通信。每次开机应用 provider 后，普通应用默认限用 IPv4。`underlay` 允许 Tailscale 通过底层 IPv6 联网，`off` 同时关闭底层 IPv6。配置重载、接口热插拔和重连都继承当前限制。

客户机在 `net ipv6 underlay` 或 `off` 成功返回时原子发布接收限制，驱动随即切换各发送端的阶段。注入代理激活失败时，测试核对内核的 IPv6 过滤状态，并持续执行同样的限制。明确请求 `net ipv6 on` 时，驱动先切换各发送端的阶段，客户机在发起命令时开放接收。切换地址族期间，IPv4 仍使用原联网窗口。

`traffic-phases.json` 记录发送阶段、各流状态和地址族权限，`observations-final.jsonl` 记录每条消息的接收窗口、权限和实际出口。发送阶段取自探针准备消息时，接收标记取自目标端加锁写记录时。标记中的 `ipv6_grant` 指明本次开放 IPv6 的起始阶段。普通应用的 IPv6 权限一旦撤销，先前的消息即使在重新开启双栈后送达也会使测试失败。排查时结合实例、连接、序号及出口，区分在途消息、接收端处理延迟和限制生效后的违规发送。

网络命令执行期间，探针持续发送。检查点分别记录同步命令和探针观察耗时。命令返回后，所有发送端、通信流和接收记录检查共用 45 秒观察期限，单次查询最多 10 秒。常规 `network` 检查用模拟时钟验证慢命令、逐步就绪、探针停滞和命令失败。

`vm-network-local` 在要求联网和手动断开两种状态下，分别停用再启用 NetworkManager 连接、拔出再插回虚拟网线。拔插由 QEMU 控制，测试核对 `eth1` 的 carrier、网络观察器识别的物理链路和代理状态。插回网线后，要求联网的系统须自行恢复 IPv4、IPv6 的直连和代理通信，手动断开的系统须保留断开意图，代理保持停止。

手动断开命令（`net lock`）执行期间，通信仍须经过授权出口。命令成功返回时，客户机在同一次调用中原子发布阻断标记。即使物理链路恢复，普通应用和经 Exit Node 转发的应用仍须保持阻断。测试驱动明确请求 `net protect` 时，先在共享目录写入待执行的恢复阶段，再切换各发送端的阶段，随即发起连接，无需等待探针完成新一轮发送。接收端直到命令实际发起时才重新允许送达。请求重连前发出的消息一律不得迟到。

每次意外掉线后，重连前检查 Lockdown 状态、内核出站和转发链的默认丢弃策略及实际阻断效果。掉线前已建立的 TCP 连接可以在保护恢复后经原授权出口续传一条待确认消息。发送实例、通信流、两端连接身份、对端地址和端口必须吻合，序号须紧接上一条。

如果消息送达前链路再次意外中断，只要用户始终要求联网且该流的授权持续有效，原连接仍可续传这条消息。重复掉线不会增加可续传的条数。再次获得续传资格需要该连接在恢复后有新的正常送达记录。手动断开、重启或撤销通信权限会使相应的待确认消息失效。重连后才到达的旧 UDP 消息、新 TCP 连接上的旧消息和稳定阻断期间发出的消息都会使测试失败。

仅在用户要求联网且 QEMU 突然拔线时，测试通过本机唯一外网接口 `eth1` 的累计发包数和发送字节数判断离线期间是否继续发包。确认载波消失时和准备插回前各采样一次，`traffic-phases.json` 分别在 `before-link-loss` 阶段的 `eth1` 和 `blocked` 阶段的 `outage.eth1` 保存读数。两次载波读数均须为零，接口索引、载波变化次数和两项发送计数必须保持不变。

在途消息可能在断线期间才到达目标端。发送阶段标签能表明探针何时准备消息，无法单独确定数据离开网卡的时刻。测试保留原接收窗口，并在接收日志中记录拔线前、确认断线及请求恢复这三个位置。拔线至请求恢复之间，只允许带有本次拔线前阶段标签的消息首次经授权出口送达。带有断线、稳定阻断或提前恢复标签的消息均使测试失败。手动断开或 NetworkManager 停用连接时，接收窗口保持关闭。

TCP 探针逐条等待回复，确认断线后每条连接最多还能送达一个在途请求。首次观察到的连接也须有完整的两端身份。已有接收记录的连接须保持两端身份不变，序号紧接上一条。离线期间送达的请求不会再为下一条消息提供续传资格。

接收端在同一把锁下记录送达顺序、共享目录中的接收标记和各次检查的位置。阻断标记生效期间不得收到持续探针，判定依据是接收记录及发送阶段，无需同步各台 VM 的时钟。普通用户、Docker、Compose 和 Exit Node 的 HTTP 阻断请求分别携带场景、阶段和来源标记。测试核对 `curl` 的连接错误或超时，并在阻断检查结束时和最终审计时确认目标端未收到这些请求。常规 `network` 检查使用同一套判定逻辑回放合法续传、错误出口和迟到消息。

目标端的每个 UDP 监听地址独立收包。套接字可读时，监听线程在观测锁内非阻塞读取数据报，随即读取接收标记并写入日志，释放锁后再回复。`received` 和 `time` 分别记录应用取到数据报和写入观测时的单调时钟读数，差值用于分析处理延迟。关闭窗口内收到的数据报仍会使测试失败。

### 图形交互

`sandbox` 构建遇到内核明确拒绝创建 user namespace 时可跳过该项实测。`vm-sway` 必须以非 root 的 `desktop` 用户运行 [Bubblewrap 实测](../tests/integration/bwrap_sandbox.py)，核对 user、网络和 PID namespace、挂载、单文件只读挂载及信号转发。测试先确认用户能读取合成文件，再通过 `/proc/<pid>/root` 与 `firefox --xpcshell` 检查各 CLI 与桌面沙箱的实际文件视图（包括遮蔽 `/persist`、`~/.ssh`、`~/backups`、仓库 `.secrets` 与运行态凭据，同时验证系统 `/etc/localtime` 与 `TZ` 环境变量时区解析）。`bat` 的 `ro-full` 允许读取这些文件，写入工作区须得到 `EROFS`。

GUI 场景共用[公共桌面驱动辅助代码](../infra/testing/gui.py)。交互期间使用桌面原生的闲置控制，测试自动锁屏时恢复生产调度。确认焦点后，Qt 场景通过 VM 键盘验证默认输入英文，按 Shift+B 后仍能直接输入小写字母。随后单按左 Shift 切到全拼，提交“你好”后用 Super+Space 切回英文并继续输入。网页和终端先确认 Fcitx 已激活拼音再输入。Qt 和网页控件报告预编辑与提交状态，终端以实际读取到的内容确认提交。登录和解锁等待当前 greeter 的密码焦点或锁屏程序的就绪信号。

每次输入共用一个单调时钟期限，保留阶段、耗时和应用观察到的状态。OCR 保留识别出的文本行，再合并同一基线的片段。命中和失败都保留截图与识别记录。失败采集分别执行 journal、状态和截图，各自有时间上限。采集和关机错误附在原始失败之后。

涉及调度和输入时序的改动，可以用 [CPU 竞争配置](../tests/vm/cpu-pressure.nix)运行同一场景。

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
