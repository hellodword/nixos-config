# 网络分流、早启动闭锁与 `net` 控制面

`site.network.enable` 控制整套透明分流、加密 DNS 与内核闭锁网络栈。模块默认关闭，[laptop profile](../profiles/laptop/network.nix) 默认启用。

| `site.network.enable` | 主机行为 |
| --- | --- |
| `true` | 内核早启动表 `inet site_boot_veto`（`priority 5`）在 `network-pre.target` 前闭锁未授权流量；`site-dns`（`dnsdist 2.1.3`）承担四端口前置策略分流、DoH/DoT 顺序回退与缓存；`sing-box 1.14.8` 经本地回环 WireGuard 隧道接管连接、分配并恢复 FakeIP，并在 `10800` 提供显式 HTTP/SOCKS 混合代理；全系统通过单一 `net` CLI 操作 |
| `false` | 使用主机的常规系统网络与解析器 |

显式代理监听 `0.0.0.0:10800`，双栈模式另监听 `[::1]:10800`。入站策略限定可访问的来源，显式代理与透明流量共用同一套分流规则。变更 `site.network.enable` 时用 `nixos-rebuild boot` 安装启动代次并重启；日常门禁切换、直连排除、规则校验应用、用途选路、DNS 缓存管理与地址族切换均通过 `net` 在运行期完成。宿主服务从 Nix store 启动 `dnsdist` 与 `sing-box`，开发调测工具由 `nix develop .#laptop` 提供，见[开发环境](validation.md#开发环境)。

```mermaid
flowchart LR
  Client["宿主应用 / systemd-resolved / Docker :53 / Tailscale Exit"] -->|127.0.0.1:5302 · 169.254.53.53| DD["site-dns (dnsdist 2.1.3)"]
  SBIn["sing-box transparent / :10800 显式代理 DNS"] -->|127.0.0.1:5302| DD
  DD -->|private/reject: NXDOMAIN · HTTPS/SVCB: 空 NOERROR · *.ts.net: 100.100.100.100| DD
  DD -->|仅 :5302 公共域名 A/AAAA (零缓存, TTL 1~5s)| Fake["sing-box alloc-in (127.0.0.1:5303 -> FakeIP)"]
  DD -->|非 A/AAAA · fakeip-exclude · :5300 真实解析 · :5301 bootstrap| Up["DoH(1,2) + DoT(3,4) 顺序回退上游池"]
  Direct["net direct / *-direct 浏览器 / br-site-direct"] -->|169.254.53.54 / 127.53.x.y| DirectDD["site-network-exclude-dns (直连 dnsdist)"]
```

网络栈按三层职责运行：

- **内核早启动闭锁与运行态身份**：`nftables.service` 在 `network-pre.target` 前直接加载不依赖任何持久态密钥或外部守护进程的 `inet site_boot_veto`（`priority 5`）。回环 WireGuard 密钥（`client.key`、`client.pub`、`gateway.key`）与 Mullvad 运行态配置全部生成于内存文件系统 `/run/site-network`（`RuntimeDirectoryPreserve=yes`）。
  - `Closed`（冷启动初始态及地址族切换过渡态）：仅放行 `lo`、DHCPv4（`68->67`）、DHCPv6（`fe80::/10` `546->547`）与 `hoplimit 255` 的链路本地 NDP/MLD（含 `ip6 saddr ::` 的 RFC 4862 DAD 报文），其余流量全部丢弃。
  - `Lock`（主动断网锁死态及服务未就绪降级态）：在 `Closed` 基础上放行 `tailscaled` 底层加密包（`meta mark & 0xff0000 == 0x80000`）、`tailscale0` 上的 Tailnet 通信与 MagicDNS（`100.64.0.0/10`、`fd7a:115c:a1e0::/48`）、`/mullvad-exclusions` 排除流量（含 `net direct` 与 `br-site-direct`）及受管容器网桥间已标记连接（`ct mark 0xf41`）。
  - `Protect`（日常保护态）：仅在 `mullvad-daemon`、`site-dns`、`sing-box` 全部处于 `active`，本地隧道已连接，且经 `127.0.0.1:5300` 真实解析探针验证通过后放开门禁；任一核心服务停止或崩溃时经 `ExecStopPost` 立即回退至 `Lock`。
- **运行期控制面**：在无网络且只读挂载输入的独立 `DynamicUser` 沙箱中执行 `dnsdist` 与 `sing-box` 原生配置校验，按 `site-dns.service` 先就绪（保住 `:5301` bootstrap）、`sing-box.service` 后启动、探针通过后切入 `Protect` 的严格顺序原子切换代次，并将公开运行态摘要原子发布到 `0644` `/run/site-network-policy/public-status.json` 供 `net` 与 Waybar 免 `sudo` 读取。
- **维护者本机输入**：`/usr/local/etc/sing-box/outbounds.json`（及可选 `chain.json`）中的代理节点与凭据，以及 `/usr/local/etc/network-policy/` 下的 `route.d/`、`connection.d/`、`selections.json` 和 `fakeip-exclude.jsonc`。

## `net` 命令行与日常排障

全系统统一通过 `net` 命令管理网络栈，配备完整 Bash 补全（`share/bash-completion/completions/net`，覆盖子命令、用途组名、候选出口名及 `net direct` 后的命令委派补全）。命令成功返回 `0`，运行期故障返回 `1`，参数或用法错误返回 `2`。

### 子命令速览

```sh
net                                    # 免 sudo (<30ms) 查看门禁态、物理链路、IPv6、服务、用途节点与建议动作
net status --json                      # 输出与 Waybar 共用的结构化公开状态快照
net protect                            # 请求进入日常保护态（对账隧道、DNS 与代理并通过探针后切入 Protect）
net lock                               # 主动锁死普通出网流量（保留 Tailnet 与 net direct，门禁切入 Lock）
net direct [--dns URL] [CMD...]        # 在排除 cgroup 与私有挂载命名空间中运行直连命令或交互 shell
net direct dns [show|set URL...|reset] # 查看、临时覆盖或恢复本次开机排除环境与 site-direct 共用 DNS
net trace [--connect] <DOMAIN|IP|URL>  # 静态命中规则序号 + :5302 FakeIP 与 :5300 真实解析对比 + :10800 握手实测
net watch [FILTER]                     # 自动读取 clash-secret 流式展示实时连接、命中规则、出口节点与上下行速率
net exit [set <PURPOSE> <EXIT>|reset <PURPOSE>] # 查看各用途测速并原子更新 selections.json 热切换出口
net dns [status|flush]                 # 查看各组 DoH/DoT UP/DOWN、切备计数与缓存命中率，或清空本机 DNS 缓存
net check                              # 在无网络沙箱中校验候选策略并直接输出规则差异或具体语法/引用错误
net apply                              # 校验并原子切换生效代次，服务启动失败自动回滚上一代次
net ipv6 [status|on|underlay|off]      # 查看或原子切换运行期 IPv6 模式与包过滤守卫
net logs [all|dns|proxy|tunnel] [-f]   # 聚合查看或实时跟踪 site-dns、sing-box、链路/容器守护进程与 Mullvad 日志
```

需要特权的子命令在交互终端下自动通过 `sudo` 提权；`net direct` 在无终端的桌面图形会话下自动调用 `pkexec` 弹出 Polkit 鉴权窗口。

### 状态面板、Waybar 与策略热更新

`net`（等价于 `net status`）直接读取 `0644` `/run/site-network-policy/public-status.json`（父目录 `/run/site-network-policy` 权限为 `0755`，代次目录与凭据文件保持 `0750`/`0640`/`0600` 隔离），无需 `sudo` 即可在 30 毫秒内展示：

- 当前门禁态（`Protect` / `Lock` / `Closed`）、操作员连接意图与当前策略代次哈希；
- 物理网卡（接口名、默认网关、IPv4/IPv6 地址）与当前 IPv6 模式及内核包过滤状态；
- `site-dns`、`sing-box`、Mullvad 隧道及 `tailscaled` 的运行状态（离线或主动 `net lock` 时标注预期停止状态）；
- 各业务用途当前生效出口、固定标记与最新延迟；
- 最近异常阶段摘要与下一步建议命令。

Sway 状态栏 Waybar 的 `custom/net` 模块共用同一数据源（`net status --waybar`），以绿（`Protect`）、黄（`Lock`）、红（`Closed` 或预期联网但服务降级）区分状态，悬浮可查看完整链路、节点与异常提示。

`net check` 与 `net apply` 在 `/run/site-network-policy/.lock` 之外将输入拷入只读临时目录并启动无网络 `DynamicUser` 校验单元，依次执行 JSONC 标准化、正则检查、`dnsdist --check-config` 与 `sing-box check`。校验失败时保留生效代次不变，将完整日志写入 `0600` `last-prepare.log` 并直接在终端输出具体报错位置；校验通过时对比当前生效代次输出片段来源与规则差异。`net apply` 取得 `.lock` 后核对并发代次未漂移，原子切换 `/run/site-network-policy/current`，按配置哈希最小化重启范围（仅连接规则或节点变化时不中断已健康运行的 `site-dns`），任何激活步骤失败自动回退上一代次并记录 `last-error.{json,log}`。

`site-network-underlay.service` 通过 `ip monitor link address route` 跟踪具备有效 `scope global` 地址（排除 `tentative`、`deprecated`、`dadfailed`）的物理默认路由，在锁内更新 `/run/site-network-underlay/underlay.json` 并触发对账。物理链路离线、缺少 `outbounds.json` 或执行 `net lock` 时，`sing-box.service` 保持干净 `inactive`（`Result=success`），切换 Wi-Fi 或拔插网线均保持操作员设定的 `Lock`/`Protect` 意图。

### 按症状排障

| 症状 | 首查命令 | 重点观察与下一步 |
| --- | --- | --- |
| 切换 Wi-Fi 后无法出网 | `net`、`nmcli device status` | 核对门禁态（若为 `intent: lock` 运行 `net protect`）、物理网卡地址与网关、隧道及探针异常提示 |
| 单个域名失败或走错出口 | `net trace --connect <域名或URL>` | 同屏核对静态命中片段与规则序号、`:5302` FakeIP 与 `:5300` 真实解析结果及 `:10800` 实际握手连通性 |
| DNS 解析慢或上游异常 | `net dns status`、`net logs dns` | 查看各组跨服务商 DoH/DoT `UP`/`DOWN` 状态、同请求顺序切备计数与缓存命中率，必要时 `net dns flush` |
| 修改节点或规则未生效 | `net check`、`net apply` | 直接查看终端打印的校验报错或规则差异；激活回滚时用 `net logs proxy` 核对守护进程输出 |

## 四端口加密 DNS 前置与顺序回退

`site-dns.service`（`dnsdist 2.1.3`）作为全机唯一策略 DNS 前置大门，与 `sing-box` 的职责严格正交：

1. **客户端策略口（`127.0.0.1:5302`、`[::1]:5302`、`169.254.53.53:53`、`[fd53:53:53::53]:53`）**：
   - `systemd-resolved` 固定指向 `127.0.0.1:5302`（关闭本地缓存与回退解析器）。
   - `inet site_dns` 在 `output` / `prerouting`（`priority -105`）将宿主普通进程、普通 Docker 网桥与 Tailscale Exit Node 对外 TCP/UDP `53` 的明文请求重定向至 `169.254.53.53` / `fd53:53:53::53`，并将发往 Mullvad 隧道网关 `10.67.0.1:53` / `[fd66:105::1]:53` 的查询统一标记并 `dnat` 至 `127.0.0.1:5302` / `[::1]:5302`，确保 `Protect` 与 `Lock` 双态解析路径一致。
   - 本地直接拦截客户端自带的 EDNS Client Subnet（返回 `REFUSED`），对 `private`/`reject` 规则及 `18.198.in-addr.arpa`、`19.198.in-addr.arpa`、`0.0.0.0.2.0.0.0.1.0.0.2.ip6.arpa` 反向查询直接返回 `NXDOMAIN`，对 `HTTPS`/`SVCB`（及 `underlay`/`off` 模式下的 `AAAA`）返回空 `NOERROR`，对 `*.ts.net` 转发至 `100.100.100.100`。
   - 仅客户端策略口上未命中 `fakeip-exclude` 的公共域名 `A`/`AAAA` 查询转发至 `sing-box` 的回环分配器入站 `alloc-in`（`127.0.0.1:5303`），禁用 `dnsdist` `PacketCache` 并强制 `LimitTTLResponseAction(1, 5)`；其余记录类型（`TXT`/`MX`/`SRV`/`PTR` 等）与排除域名直接走对应加密上游池。
2. **特权真实解析口（`127.0.0.1:5300`、`[::1]:5300`）**：
   - 始终返回加密上游的真实地址与原始缓存 TTL，绝不返回 FakeIP。
   - `inet site_dns` 在回环出站按套接字静态属主（`meta skuid { 0, "sing-box" }` 及启用 VirtualBox 时的 `skgid "vboxusers"`）放行，非授权本地进程请求立即拒绝（TCP RST / ICMP reject），防止普通进程绕过 FakeIP 探测真实解析。
3. **纯数字 IP 引导口（`127.0.0.1:5301`）**：供 `sing-box` 代理节点自身连接域名做 `dns-bootstrap` 直连解析，避免循环依赖。
4. **跨服务商 DoH -> DoT 顺序回退与 `lazy` 健康检查**：
   - [dns-upstreams.toml](../data/network/dns-upstreams.toml) 为 `direct`（CN 直连）与 `proxy`（经 `sing-box` TCP 隧道远端连接）各声明 4 路加密上游，按跨服务商 DoH `:443`（`order = 1, 2`）优先、DoT `:853`（`order = 3, 4`）兜底排序。
   - 所有上游强制 TLS 证书链与主机名校验，默认覆写发送 `/0` ECS（保留自定义策略组前缀），启用 `lazy` 健康检查（`SampleSize=8`、`MinSampleCount=1`、`Threshold=25`、`FailedInterval=3s`、无指数退避）。
   - 请求标记 `dq:setRestartable()`：当首选健康上游超时或返回非 `NOERROR`/`NXDOMAIN`（如 `SERVFAIL`）时，`dnsdist` 在同一客户端请求内自动切至下一健康上游重试一次并累加切备计数，主备共用同一组 `PacketCache`。

## 直连排除环境（`net direct`）

`net direct` 让指定命令或交互式 shell 进入 `/mullvad-exclusions` 排除 cgroup 与私有挂载命名空间，直接通过物理网卡出站并使用返回真实地址的独立加密 `dnsdist`（`site-network-exclude-dns.service`，监听 `169.254.53.54:53`），在降权回调用用户后完整保留当前工作目录、环境变量与 `SSH_AUTH_SOCK`。

处于排除环境时，交互式 Bash 从 `/proc/self/cgroup` 识别 `mullvad-exclusions` 并在[提示符](desktop.md#bash-提示符)最左侧显示粗体红色 `[DIRECT]`，输入 `exit` 即可退出。

```sh
net direct                                                   # 进入当前用户的直连排除 shell（提示符显示 [DIRECT]）
net direct curl https://example.com/
net direct --dns tls://1.1.1.1 -- curl https://example.com/  # 仅当次命令使用独立临时解析器（127.53.x.y）

# 管理本次开机期间排除环境与 site-direct 容器网桥共用的上游 DNS
net direct dns show
net direct dns set tls://223.5.5.5 https://120.53.53.53/dns-query
net direct dns reset
```

桌面同时提供 `firefox-direct` 与 `google-chrome-direct`（均支持重复传入 `--dns SERVER`），使用独立持久化的配置与缓存目录，在应用沙箱内经 `net direct` 直接访问物理网络，可与受保护的常规浏览器并行运行；无终端鉴权失败或已有实例占用同一配置锁时通过桌面通知提示。

## 地址族与运行时切换

`site.network.ipv6.mode` 决定开机默认地址族（laptop 启用 Tailscale 时默认为 `underlay`，否则为 `off`），运行期可通过 `net ipv6` 原子切换：

```sh
net ipv6 status
net ipv6 on
net ipv6 underlay
net ipv6 off
```

| 模式 | 物理网络与 Tailscale | 应用、Docker 与 Exit Node |
| --- | --- | --- |
| `on` | 物理接口与 Tailnet 均启用双栈 | 双栈（glibc 与 `sing-box` 优先 IPv4） |
| `underlay` | 物理接口允许 IPv6 链路控制与 Tailscale 底层传输，回环保留 `::1`，Tailnet 接口仅 IPv4 | 仅 IPv4（含 `net direct` 外部连接） |
| `off` | 所有接口禁用 IPv6，Tailscale 经 IPv4 连接 | 仅 IPv4 |

切换期间先挂起 `Closed` 门禁与 IPv6 包过滤守卫，再重配接口并激活新代次 DNS/代理策略，待隧道与探针就绪后恢复保护；任一步骤失败均保持对外 IPv6 阻断并回滚至原地址族，详情可通过 `net ipv6 status` 查看。

## 用途选路、Clash API 与规则体系

`site.network.purposeRouting.enable` 加载 [purposes.toml](../data/network/purposes.toml) 中的有序用途目录（拦截 `pcdn`，按国内/海外分流 SSH/RDP、`downloads`、DoH/DoT 及 `cryptocurrency`、`ai`、`payment`、`giffgaff`、`linuxdo`、`streaming`、`apns`、`social`、`hideme`、`tiktok`、`google`、`microsoft`、`apple` 等业务组，未命中域名兜底至 `hideme`）。

laptop 默认启用回环 Clash API（`127.0.0.1:9090`）：未提供外部非空 `clash.secretFile` 时，开机自动在 `/run/site-network-policy/clash-secret`（`0640 root:site-network-policy`）生成随机 Bearer token，`net`、`net watch` 与 `net exit` 自动读取该凭据，无需手工配置密钥。

通过 `net exit` 可查看各用途候选出口与测速，并将指定用途持久化固定到订阅授权的逻辑出口（原子写入 `/usr/local/etc/network-policy/selections.json` 并立即热生效）：

```sh
net exit
net exit set proxy edge-native
net exit set ai west-native
net exit reset ai
```

### 规则片段、节点与独立接口

| 入口 | 内容 |
| --- | --- |
| `site.network.routeFragments` | 声明式共享域名 route 片段（同时编译入 `dnsdist` 与 `sing-box`） |
| `site.network.connectionFragments` | 声明式 `sing-box` 原生连接 route 片段 |
| `/usr/local/etc/network-policy/route.d/*.{json,jsonc}` | 本机共享域名片段（同名文件整份覆盖声明式片段） |
| `/usr/local/etc/network-policy/connection.d/*.{json,jsonc}` | 本机连接片段（支持 IP、端口、协议或具体节点 tag；同名整份覆盖） |
| `/usr/local/etc/network-policy/selections.json` | 由 `net exit` 维护的用途固定出口映射 |
| `/usr/local/etc/network-policy/fakeip-exclude.jsonc` | 需向客户端直接返回真实 IP 的 `{"domain": [...], "domain_suffix": [...]}` 清单 |
| `/usr/local/etc/sing-box/outbounds.json` | 运行时代理节点与 `endpoints` 凭据（支持 JSONC，链式模式旁挂 `chain.json`） |

片段按文件名 UTF-8 字节序合并（例如 `30-local.json` 位于 `20-private.json` 之后、`40-purpose-*.json` 之前）。`sing-box` `route` 层不执行全局预解析：`direct` 出站使用 `dns-policy`（`:5300`），代理出站将 FakeIP 还原后的域名交由远端代理节点解析，节点自身连接域名使用 `dns-bootstrap`（`:5301`）。`outbounds.json` 中声明 `system: true` 的独立 WireGuard/OpenVPN `endpoints` 可在 `connection.d` 中按 `tag` 引用，或通过 `net direct curl --interface foo ...` 绑定使用。

Flake 输入锁定的地理规则集通过以下命令推进并在下次系统代次构建后生效：

```sh
nix flake update sing-box-geosite sing-box-geoip
```

## FakeIP、私网访问、Tailscale、容器与日志

- **FakeIP 与异常恢复**：公共域名 `A` 从 `198.18.0.0/15` 分配，双栈 `AAAA` 从 `2001:2::/48` 分配，映射持久化于 `/var/lib/sing-box/cache.db`。若断电导致部分映射丢失，`20-unmapped-fakeip.json` 直接 `reject` 未还原出域名的 FakeIP 连接，防止落入私网直连；执行 `net dns flush` 并重连应用（或依次 `net lock`、`net protect`）即可重新分配恢复。
- **私网开发访问与公网入站**：`site.network.localAccess.enable` 允许 RFC1918 IPv4、Tailnet 与受管非隔离 Docker 网桥（`@docker_bridges`）双向原生通信及访问宿主开发端口（含 `:10800` 显式代理与 mDNS/KDE Connect 发现），并以 `pref 92` 策略路由保持二级子路由下跨网段上级内网可达；公网入站严格限制为防火墙显式声明端口。
- **Tailscale 与 Exit Node**：`tailscaled` 运行在排除 cgroup 中，底层控制面、STUN、DERP 与 P2P UDP 直接走物理网卡（标记 `0x80000/0xff0000` 在 `Lock` 态下持续放行，确保断网锁死时仍可经 Tailnet 远程救援）；其他设备将本机选为 Exit Node 时，其流量与公共 DNS 进入本机 FakeIP 与透明分流保护路径。
- **Docker 与 `site-direct`**：默认网桥使用 `169.254.53.53`，自建/Compose 网桥经 `127.0.0.11` 转交宿主；`site-container-network.service` 维护路由表 `64500`（`pref 94`）与 `site-direct` 直连网络（加入 `--network site-direct` 的容器直接走物理网卡并使用 `net direct dns` 管理的解析器）。
- **日志聚合与轮转**：`site-dns`、`sing-box`、`site-network-underlay`、`site-container-network` 与 `mullvad-daemon` 统一写入系统默认 journal，`/var/log/mullvad-vpn/*.log` 每 5 分钟按日或超 16 MiB `copytruncate` 压缩轮转（保留 4 份归档、最长 7 天），日常统一通过 `net logs [all|dns|proxy|tunnel] [-f]` 检索。laptop 与 VPS 均通过 `chrony` 执行 NTS 认证校时（`chronyc sources` / `chronyc authdata`）。
