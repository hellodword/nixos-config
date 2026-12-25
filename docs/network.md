# 网络分流与 Lockdown

`site.network.enable` 控制整套网络策略。模块默认关闭，[laptop profile](../profiles/laptop/network.nix) 默认启用。

| `site.network.enable` | 主机行为 |
| --- | --- |
| `true` | dnsdist 与 dnsproxy 按组竞速查询加密 DNS 上游。Mullvad Lockdown 保护整机流量，sing-box 通过本地 WireGuard 隧道接管连接，用 FakeIP 恢复域名，并在 `10800` 提供 HTTP/SOCKS 混合代理 |
| `false` | 使用主机的常规系统网络与解析器 |

显式代理监听 `0.0.0.0:10800`，双栈模式还监听 `[::1]:10800`。入站策略限定可访问的来源，显式代理和透明流量使用相同的分流规则。变更主开关时用 `nixos-rebuild boot` 安装启动代次并重启。日常调整节点、本机规则或地址族使用下文的运行期命令。宿主服务从 Nix store 启动 sing-box，交互式 CLI 由 `nix develop .#laptop` 提供。见[开发环境](validation.md#开发环境)。

```mermaid
flowchart TD
  App["应用与系统服务"] --> MV["Mullvad / Lockdown"]
  MV --> WG["sing-box WireGuard endpoint"]
  WG --> SB["sing-box 分流"]
  SB -->|direct| Physical["物理出口"]
  SB -->|proxy / 用途组| Remote["代理节点"]
  SB -->|公共 A/AAAA| Fake["FakeIP 地址映射"]
  SB -->|真实目标解析及其他 DNS 查询| DD["dnsdist 分类与组缓存"]
  DD --> Race["dnsproxy 组内并发"]
  Race --> Filter["dnsdist 响应过滤与 TLS 认证"]
  Filter -->|固定目的地隧道| SB
```

网络栈按三方职责协作：

- **Nix 声明层**：负责 DNS 拓扑、Mullvad Lockdown 保护策略、`sing-box` 稳定配置骨架、服务依赖与保护性策略路由。
- **运行期控制面**（`network-policy`、`site-network-underlay`、`network-ipv6`）：负责跟踪物理链路变化、合并本机节点与规则片段、在无网络且只读输入的独立沙箱中执行原生校验、原子切换生效代次并在异常时自动回退。
- **维护者本机输入**：`/usr/local/etc/sing-box/outbounds.json` 中的代理节点与凭据、`/usr/local/etc/network-policy/{route.d,connection.d}` 中的个人规则片段，以及外部代理节点自身的连通性由维护者负责。

## 日常操作与排障

### 状态检查、策略应用与 Lockdown 控制

```sh
sudo network-policy status
sudo network-lockdown status
sudo network-lockdown disconnect
sudo network-lockdown connect
sudo network-policy check
sudo network-policy apply
sudo network-ipv6 status
systemctl status site-dns site-dns-race-cn site-dns-race-global sing-box site-network-underlay
```

`sudo network-policy status` 显示本次开机的连接意图、物理接口与网关、Mullvad 隧道状态、当前策略代次和地址族，以及各服务的 `ActiveState`。代理应当停止时，状态行标记 `(expected inactive)`。若有失败记录，输出还包含对应的日志路径。

`network-policy check` 和 `apply` 都在 `/run/site-network-policy/.lock` 之外生成并校验候选策略。临时 systemd 服务使用 `DynamicUser=yes`、独立网络命名空间和只读输入，运行 dnsdist 与 sing-box 的原生校验。缺少 provider 文件时使用仅供 schema 校验的节点。`site.network.policyReadOnlyPaths` 中的绝对路径同时只读挂载到校验服务和 `sing-box.service`。

`check` 打印片段顺序、规则和出口。`apply` 在锁外完成候选校验后取得 `.lock`，先核对校验期间生效代次未被并发更新覆盖（若发生变化则重新基于最新状态校验），再原子切换 `/run/site-network-policy/current`，按各服务配置的哈希与运行状态决定启动和重启范围（含自动拉起处于 `inactive` 的已启用 DNS 单元并等待就绪，仅节点内容变化且已处于健康运行态的 DNS 进程继续保持不中断）。校验失败保留生效代次，校验日志写入仅 root 可读的 `last-prepare.log`。激活失败时，控制进程尝试恢复上一代策略和服务，错误详情保存在同目录的 `last-error.log` 和 `last-error.json`。

`network-lockdown disconnect` 和 `network-lockdown connect` 分别调用 `network-policy lockdown disconnect` 和 `network-policy lockdown connect`，将 `/run/site-network-policy/intent.json` 的 `connected` 字段设为 `false` 或 `true`。本次开机默认请求连接。命令成功返回 `0`，运行失败返回 `1`，参数错误返回 `2`。手动操作、策略激活和链路观察器共用 `.lock` 串行协调隧道与代理状态。观察器在锁内发布 `/run/site-network-underlay/underlay.json`，释放锁后调用 `network-policy reconcile-runtime`（若瞬态对账失败则记录日志并按 1 秒周期重试，不使观察守护进程崩溃退出），由它在同一把锁内读取最新状态。

`site-network-underlay.service` 使用 `underlay.py` 监听 `ip monitor link address route`。它先筛出链路可用且具有对应地址族有效 `scope global` 地址的物理网卡，排除 tentative、deprecated 和 dadfailed 地址，再从主路由表选默认路由。同一地址族按 metric、接口名排序，双栈时优先选 IPv4。探测出错保留上次结果，1 秒后重试，无需等待新链路事件。成功探测且没有可用路由时发布 JSON `null`。

物理链路离线、生效代次缺少 provider，或用户手动断开时，`sing-box.service` 保持 `inactive`，服务结果为 `success`。离线时仍可用 `network-policy apply` 切换代次，用 `network-ipv6` 切换地址族。手动断开同时停止本地隧道并保持 Mullvad Lockdown 阻断，切换 Wi-Fi 或链路断开重连都保留该意图。`connect` 请求恢复隧道，协调器在物理链路与已应用的 provider 都就绪时绑定接口并启动代理。

### 按症状排障

| 症状 | 首查命令 | 重点观察与下一步 |
| --- | --- | --- |
| 切换 Wi-Fi 后全部断网 | `sudo network-policy status`、`nmcli device status` | 先看连接意图，再核对所选物理接口、地址、网关和隧道状态 |
| 单个域名失败或走错出口 | `resolvectl query --cache=no <域名>`、`dig @127.0.0.1 -p 5300 <域名> A` | 区分应用侧 FakeIP 与本机真实解析，再用 `network-dns-log` 定位命中规则、解析组与出口 |
| 修改了节点或个人规则未生效 | `sudo network-policy check`、`sudo network-policy apply` | 校验失败查 `/run/site-network-policy/last-prepare.log`，激活或回退异常查 `last-error.log` |

1. **切换 Wi-Fi 后全部断网**
   - 若 `Connection intent` 为 `disconnected`，需要恢复时执行 `sudo network-lockdown connect`。若意图为 `connected`，核对无线网卡的地址和默认路由。链路可用而生效代次缺少 provider 时，配置节点文件后执行 `sudo network-policy apply`。
   - 若物理链路已连接但底层绑定或隧道未恢复，在系统默认 journal 中检查物理探测与守护进程：`sudo journalctl -u site-network-underlay -u mullvad-daemon -n 80 --no-pager`。
   - 若底层接口与 Lockdown 正常，在 `network` 命名空间 journal 中检查解析与分流进程：`sudo journalctl --namespace=network -u site-dns -u site-dns-race-cn -u site-dns-race-global -u sing-box -n 80 --no-pager`。
2. **单个域名失败或走错出口**
   - 在宿主机终端执行 `resolvectl query --cache=no example.com`。公共域名的 A 记录可见 `198.18.0.0/15` 中的 FakeIP，双栈时 AAAA 记录可见 `2001:2::/48` 中的 FakeIP。
   - 执行 `dig @127.0.0.1 -p 5300 example.com A` 直接请求本机 `dnsdist` 真实解析端口，确认对应解析组能否拿到有效上游记录。
   - 执行 `sudo journalctl --namespace=network -u site-dns-events -o cat --no-pager --since '10 minutes ago' | network-dns-log --name example.com`，观察命中的片段文件名、规则下标、解析组 `group` 与目标 `outbound`。
   - 对照 `sudo journalctl --namespace=network -u sing-box -n 80 --no-pager` 与显式代理测试（`curl -v --proxy http://127.0.0.1:10800 https://example.com/`）确认所选出口节点的实际连通性。
3. **修改了节点或个人规则**
   - 编辑 `/usr/local/etc/sing-box/outbounds.json` 或 `/usr/local/etc/network-policy/{route.d,connection.d}` 后，在宿主机终端运行 `sudo network-policy check` 预演片段合并顺序、规则语法与出口引用，确认通过后再执行 `sudo network-policy apply` 原子切换。
   - 准备或原生校验失败时当前生效代次保持不变，读取 `/run/site-network-policy/last-prepare.log` 查看具体语法或引用报错；切换期间服务启动失败触发自动回退时，读取 `/run/site-network-policy/last-error.log` 与 `last-error.json`。

### 日志查询与保留

DNS 事件由 dnsdist 原生 dnstap 经 UNIX socket 交给 `go-dnscollector`，写入独立 `network` 命名空间的 `site-dns-events` journal；`site-dns`、`site-dns-race-*` 与 `sing-box` 共用该命名空间，单行限额 512 KiB。

```sh
# 按完整域名筛选并解码 DNS 报文与命中规则来源
sudo journalctl --namespace=network -u site-dns-events -o cat --since '10 minutes ago' |
  network-dns-log --name example.com

# 实时查看结构化事件与策略元数据
sudo journalctl --namespace=network -u site-dns-events -o cat -f |
  jq -Rrc 'fromjson? | select(.dns.qname == "example.com") | {dns, policy: (.dnstap.extra | fromjson)}'

sudo journalctl --namespace=network -u site-dns -u site-dns-race-cn -u site-dns-race-global -f
sudo journalctl --namespace='*' -u sing-box -u mullvad-daemon -u site-network-underlay --since today
sudo tail -F /var/log/mullvad-vpn/daemon.log
sudo journalctl --disk-usage
sudo journalctl --namespace=network --disk-usage
```

| 标记或日志源 | 说明 |
| --- | --- |
| `dnstap.identity = dnsdist-client` | 客户端查询与响应；`extra` JSON 含命中片段/规则位置、规则集来源、解析组 `group`、用途 `outbound` 及策略版本 |
| `dnstap.identity = dnsdist-leg` | 加密上游分支查询与响应；`extra.upstream` 含协议、地址、端口、TLS 名称 |
| `extra.response_source` | `query`、`upstream`、`cache` 或 `self`（本地 NXDOMAIN 与客户端 ECS 拒绝属于 `self`） |
| 系统默认 journal | 512 MiB 上限、单文件 32 MiB、最长 14 天（承载备份、登录、内核与服务生命周期） |
| `network` journal | 4 GiB 上限、启用压缩、单文件 64 MiB、最长 7 天 |
| `/var/log/mullvad-vpn` | 每 5 分钟检查，按日或超 16 MiB `copytruncate` 轮转，保留 4 份压缩归档（最长 7 天） |

需要内核级 WireGuard 报文排查时，可临时执行 `printf 'module wireguard +p\n' | sudo tee /proc/dynamic_debug/control`，排查完毕改为 `-p` 关闭。

## 临时排除应用与 shell

`network-exclude` 让指定命令或交互 shell 通过原生物理网络出站，并使用返回真实地址的独立加密 DNS，同时保留当前工作目录、用户身份、环境变量与 SSH agent。

交互式 Bash 从 `/proc/self/cgroup` 判断当前 shell 是否位于[排除 cgroup](../scripts/network/mullvad_contract.json) `mullvad-exclusions`。处于排除范围时，[提示符](desktop.md#bash-提示符)最前面显示粗体红色 `[DIRECT]`。用 `exit` 可返回原来的 shell。

```sh
network-exclude                         # 进入当前用户的排除 shell（提示符显示 [DIRECT]）
network-exclude curl https://example.com/
network-exclude --dns tls://1.1.1.1 -- curl https://example.com/

# 调整本次开机期间排除环境与 site-direct 容器共用的 DNS
network-exclude dns set tls://223.5.5.5 https://223.6.6.6/dns-query
network-exclude dns show
network-exclude dns reset
systemctl status site-network-exclude-dns
```

排除环境的共用 DNS 和引导解析器默认读取 `direct` 组。`dns set` 立即更新 `/run` 中的共用 DNS 列表，重启后恢复声明值。`--dns` 为当次命令建立临时解析器，命令退出后即回收。[DNS 上游声明](../data/network/dns-upstreams.toml)

桌面提供 `firefox-direct` 和 `google-chrome-direct`（均支持 `--dns SERVER`），保留 Firejail 沙箱并使用持久化的独立配置与缓存目录，经排除网络直接走物理网卡，可与普通受保护浏览器并行运行（区别于 `firefox-origin`：`firefox-origin` 仅隔离浏览器资料目录，网络仍走系统透明分流与 FakeIP）；无终端启动鉴权失败或已有实例占用同一配置文件锁时通过桌面通知提示。

## 地址族与运行时切换

`site.network.ipv6.mode` 决定开机地址族。laptop 启用 Tailscale 时默认为 `underlay`，其余情况默认为 `off`。运行期选择在本次开机期间生效。

```sh
sudo network-ipv6 status
sudo network-ipv6 on
sudo network-ipv6 underlay
sudo network-ipv6 off
```

| 模式 | 物理网络与 Tailscale | 应用、Docker 与 Exit Node |
| --- | --- | --- |
| `on` | 物理接口和 Tailnet 均支持双栈 | 双栈，glibc 和 sing-box 优先 IPv4 |
| `underlay` | 物理接口允许 IPv6 链路控制与 Tailscale 传输，回环保留 `::1`，Tailnet 接口使用 IPv4 | 仅 IPv4，包括 `network-exclude` 的外部连接 |
| `off` | 所有接口禁用 IPv6，Tailscale 通过 IPv4 建立连接 | 仅 IPv4 |

`underlay` 和 `off` 均阻断 IPv6 转发，dnsdist 对 `AAAA` 返回空的 `NOERROR` 回答，sing-box 与 Mullvad 仅使用 IPv4。新建的 `veth*` 接口继承内核的 IPv6 禁用设置。其他接口热插拔和链路重连会触发地址族检查。

切换时先阻断对外 IPv6 流量，再配置接口并激活 DNS 和代理策略。失败时按原地址族回滚，继续阻断对外 IPv6。`network-ipv6 status` 显示接口、实际生效的包过滤状态、失败步骤及诊断日志路径。

## 用途出口与 Clash API

`site.network.purposeRouting.enable` 加载 [purposes.toml](../data/network/purposes.toml) 中的有序规则目录（laptop profile 默认启用）：

1. 先拦截 `pcdn`，再将 SSH/RDP（常见端口及嗅探出的协议）按真实公网 IP 分流：国内 `direct`、其余 `hideme`。
2. 匹配 `downloads`（GitHub Releases/GHCR、Nix/语言包仓库、系统镜像、Google 共享存储等），再处理 DoH 域名与 TCP 853（国内 IP `direct`，其余 `hideme`）。
3. 依次匹配各业务用途（`cryptocurrency`、`ai`、`payment`、`giffgaff`、`linuxdo`、`streaming`、`apns`、`social`、`hideme`、`tiktok`、`google`、`microsoft`、`apple`），随后处理中国企业海外 `@!cn` 例外（`proxy`）、国内推送 SDK 与 `cdn.jsdelivr.net`（`direct`）、Cloudflare/Fastly（`proxy`），再到 `.cn` 与 `geosite-geolocation-cn`（`direct`）、`geosite-geolocation-!cn`（`proxy`）。
4. 未命中的带域名连接统一进入 `hideme`；纯 IP 连接按 Telegram/Tor、流媒体、社交、APNs、`geoip-cn`（`direct`）匹配后兜底至 `hideme`。

通过 [VPS 订阅](vps.md#订阅与客户端导入) 下载 `?client=linux`（及 `&mode=trojan` / `&mode=trojan-chain` 备用配置）保存到 `site.network.providerFile`（root `0600`）；链式模式在同一目录放置提供 `CHAIN` 出站的 `chain.json`（root `0600`）。

在 `/var/lib/site-network/selections.json` 中可将任意用途持久固定到订阅允许的逻辑出口（仍在该出口的多条路径间自动测速择优）：

```json
{"proxy": "edge-native", "cryptocurrency": "west-native"}
```

编辑后执行 `sudo network-policy check && sudo network-policy apply` 生效。

### Clash API

`site.network.clash.enable = true` 在 `127.0.0.1:9090`（`clash.port`）启用原生控制接口，从 `clash.secretFile`（默认 `/usr/local/etc/sing-box/clash-secret`，root `0600`）加载非空 Bearer token。

- **分组 provider** 通过 `groups` 指定 `proxy`、`hideme`、`downloads`、`ai` 等用途可以选择的出口。多个候选路径组成 `自动 · <出口>` 测速组，单一路径直接使用节点 tag。Clash API 可固定具体路径或选择自动测速。别名用途（如 `payment: hideme`）跟随目标组，对应 DNS 隧道使用同一选择器。
- **非分组 provider** 只提供 `outbounds` / `endpoints`。`proxy` 选择器包含 `auto` 与全部节点，各用途组指向 `proxy`。

节点手动选择保存在持久化的 `/var/lib/sing-box/cache.db` 中，跨重启保留。

## 规则文件、节点与独立接口

| 入口 | 内容 |
| --- | --- |
| `site.network.routeFragments` | 声明式共享域名 route 片段（同时作用于 DNS 与连接分流） |
| `site.network.connectionFragments` | 声明式 sing-box 原生连接 route 片段 |
| `/usr/local/etc/network-policy/route.d/*.{json,jsonc}` | 本机共享域名片段（与声明式片段同名时整份替换该文件） |
| `/usr/local/etc/network-policy/connection.d/*.{json,jsonc}` | 本机连接片段（支持 IP、端口、协议或具体节点 tag；同名整份替换） |
| `/usr/local/etc/sing-box/outbounds.json` | 运行时 `outbounds` / `endpoints` 节点与凭据（支持 JSONC） |

连接路由按文件名的 UTF-8 字节顺序合并两类片段，DNS 只读取共享域名片段。两类片段的文件名必须彼此不同，同一类中本机文件可以按名称覆盖声明式片段。首个命中的终止规则生效，各消费者取自己可见的最后一个 `final` 定义。laptop 的片段按下表顺序匹配。

| 文件 | 内容 |
| --- | --- |
| `00-defaults.json` | 初始 `final = "proxy"` |
| `10-tailnet.json` | `ts.net` 及 Tailnet 反向域 → `tailnet`（未启用 Tailscale 时 → `private`） |
| `15-tailscale-services.json` | `tailscale.com` / `tailscale.io` → `direct`（DNS 走 CN） |
| `20-private.json` | 本地域与私网反向域 → `private` |
| `20-unmapped-fakeip.json` | 未还原出域名的 `198.18.0.0/15`、`2001:2::/48` 流量 → `reject` |
| `21-tailnet-ip.json` | 启用 Tailscale 时，无域名的 Tailnet IP → `tailnet` |
| `22-private-ip.json` | 无域名的私网 IP → `direct` |
| `40-purpose-000-domain.json`、`40-purpose-000-connection.json` | 声明用途策略的 `local` 规则集，域名片段设定 `final = "hideme"` |
| `40-purpose-001.json` 起的编号片段 | 按用途目录顺序匹配域名和连接规则 |
| `97-direct-ip.json` | `site.network.directNetworks` 非空时，将这些网段路由到 `direct` |
| `98-geoip.json` | `site.network.ipRuleSets` 非空时，将这些规则集路由到 `direct` |

个人例外按目标优先级选择文件名前缀：在 UTF-8 字节序中，`30-local.json` 排在 `20-private.json` 之后、`40-purpose-*.json` 之前，适合覆盖共享业务分流规则而保留私有域保护；`05-local.json` 则排在 `10-tailnet.json` 与 `20-private.json` 之前。

### 独立系统接口（`endpoints`）

`outbounds.json` 的 `endpoints` 可用 `system: true` 和 `name` 声明独立的 WireGuard 或 OpenVPN Client 接口。OpenVPN 的 `tls.server_name` 填写服务端证书 CN。引用本机 TLS CA 文件时，把绝对路径加入 `site.network.policyReadOnlyPaths`，供候选校验和运行中的 `sing-box.service` 只读访问。以下 WireGuard 配置创建接口 `foo`。

```json
{
  "endpoints": [
    {
      "type": "wireguard", "tag": "private-wg", "system": true, "name": "foo",
      "address": ["10.88.0.2/32"], "private_key": "REPLACE_LOCALLY",
      "peers": [{"address": "wg.example.net", "port": 51820,
                 "public_key": "REPLACE_LOCALLY", "allowed_ips": ["0.0.0.0/0"]}]
    }
  ]
}
```

- 在**分组 provider** 中，用途组只纳入 `exits.*.paths` 声明的节点。独立 endpoint 可由 `connection.d` 规则按 `tag` 引用，也可由排除进程绑定，如 `network-exclude curl --interface foo https://example.com/`。
- 在**非分组 provider** 中，`endpoints` 的 tag 会与普通 `outbounds` 一同加入内置 `auto` 和 `proxy` 候选列表。

## 共享 route 子集与规则更新

共享域名规则支持 `domain`、`domain_suffix`（`.` 开头仅匹配子域）、`domain_keyword`、`domain_regex`（Go/RE2 语义）、`rule_set`、`type = "logical"`（`and`/`or`）与 `invert`。共享规则集接受 `inline` 和指向绝对路径的 `local`。策略编译器用 `hujsonfmt` 解析 `source` 格式的 `.json` / `.jsonc`，用 `sing-box rule-set decompile` 展开 `binary` 格式的 `.srs`，校验域名条件后将规则编入 DNS 与连接配置。

在仅供连接路由使用的片段中，编译器同样通过 `hujsonfmt` 将本地 source 规则编入 `inline` 集合。本地二进制 `.srs` 经原生校验后保留为 `local` 路径，由 sing-box 直接加载。个人连接片段显式声明的原生 `remote` 规则集由 sing-box 管理。

| 动作/出口 | 真实 DNS 解析绑定 | 连接路由 |
| --- | --- | --- |
| `route` → `direct` | CN 组 | 物理出口 |
| `route` → `proxy` / 用途组 | GLOBAL 或相应用途的解析组，经对应选择器的隧道 | 对应选择器 |
| `route` → `tailnet` | Tailscale DNS（`100.100.100.100`） | `tailscale0` |
| `route` → `private` | 本地 `NXDOMAIN` | `direct` 类型出口 |
| `reject` | 本地 `NXDOMAIN` | 拒绝连接 |

宿主的 `40-purpose-000-domain.json` 和 `40-purpose-000-connection.json` 都引用 `/nix/store` 中的 `local` 种子。`flake.lock` 锁定 `sing-box-geosite` 与 `sing-box-geoip` 两个输入。`pcdn` 和 `geosite-geolocation-cn` 各自使用用途目录中固定的源提交和内容哈希。更新两个 Flake 输入后，构建并激活系统代次即可使用相应的新规则集。[用途目录](../data/network/purposes.toml)和[主机维护](maintenance.md#flake-输入与子-flake-依赖更新)

```sh
nix flake update sing-box-geosite sing-box-geoip
```

VPS 生成的移动 sing-box 订阅引用 `remote` 规则集，Shadowrocket 配置引用远程规则列表。每日工作流校验这些上游资源的可用性与格式。见[VPS 客户端订阅](vps.md#订阅与客户端导入)和[规则集检查工作流](../.github/workflows/rule-sets.yml)。

## FakeIP 与异常退出恢复

启用 `site.network.enable` 时，sing-box 使用 FakeIP，并将域名映射持久化到 `/var/lib/sing-box/cache.db`。

- 公共域名的 `A` 从 `198.18.0.0/15` 分配地址。双栈时 `AAAA` 从 `2001:2::/48` 分配地址，纯 IPv4 时返回 `NOERROR` 空回答。`HTTPS`/`SVCB` 返回 `NOERROR` 空回答，`TXT`/`MX`/`SRV` 转交真实解析器。本地域、MagicDNS 与 Tailscale 控制域名也交给真实解析器处理。
- 需向所有应用返回真实 IP 的特定域名可写入 `site.network.dns.fakeIP.excludeFile`（JSONC `{"domain": [...], "domain_suffix": [...]}`），编辑后执行 `sudo network-policy apply`。
- 若遇断电或强杀导致 `cache.db` 丢失部分 FakeIP 映射，`20-unmapped-fakeip.json` 会直接 `reject` 未还原出域名的 `198.18.0.0/15` 和 `2001:2::/48` 连接，防止未知流量落入私网直连；若旧 FakeIP 已被新域名复用，重启受影响应用（或依次执行 `sudo network-lockdown disconnect`、清理客户端 DNS 缓存、`sudo network-lockdown connect`）即可重新解析恢复。

## 私网开发访问与公网入站

laptop profile 启用 `site.network.localAccess.enable`，统一作用于宿主服务与 Docker 发布端口，体现个人移动工作站的信任与使用边界：

- **RFC1918 IPv4（`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`）、Tailnet 与受管非隔离 Docker bridge（`@docker_bridges`，含 `docker0`、`br-site-direct` 及普通 Compose 网桥）**：允许双向原生通信及访问宿主监听的 TCP/UDP 服务（含局域网 mDNS/KDE Connect 发现、`10800` 显式代理、`19990` 本地通知入口及任意临时开发端口）；局域网与 Tailnet 设备共用上述入口属于维护者显式接受的个人网络边界，IPv6 私网不套用宽松放行。
- **多级私网路由可达性（`pref 92`）**：`site-local-routes` 以幂等 `protocol 99` 策略路由将发往 RFC1918、IPv4 组播与受限广播的流量在优先级 `92` 交由主路由表 `main` 选路，刻意不加 `suppress_prefixlength 0`，使笔记本位于二级子路由下时仍能经当前物理网关正常访问上级主路由、光猫等跨网段内网管理地址。
- **公网来源**：仅放行 `networking.firewall.allowedTCPPorts` / `allowedUDPPorts`（及对应接口规则）显式声明的宿主端口；Docker `-p 8443:443` 按宿主端口 `8443` 判定。

## 明文 DNS 接管与加密竞速

启用 `site.network.enable` 时，本机普通进程、普通 Docker bridge 与 Tailscale 出口节点客户端发往外部 TCP/UDP 53 的明文查询重定向到本机 `169.254.53.53`（双栈另含 `fd53:53:53::53`）。排除进程和 `site-direct` 容器使用各自的排除解析路径。

缓存未命中时，dnsproxy 对组内所有加密分支并发查询，等待预算为 4 秒。首个返回的 `NOERROR`（含 `NODATA`）或 `NXDOMAIN` 胜出。`SERVFAIL`、`REFUSED` 或 TLS 失败会留待其他分支完成，全部失败时返回 `SERVFAIL`。默认拒绝客户端自带 ECS，对外发送 `/0`。CN 默认直连 `direct` 组的 DoH 和 DoT 端点，GLOBAL 默认并发查询 Google DoT 与 Cloudflare DoH。[DNS 上游声明](../data/network/dns-upstreams.toml)

## Tailscale

`services.tailscale.enable` 独立控制 Tailscale。同时启用 `site.network.enable` 时，Tailscale 与 Lockdown 按以下方式协作。

- `tailscaled` 经 `mullvad-exclude` 与 `run_excluded.py` 启动。脚本检查进程的排除 cgroup，识别 v1 `net_cls` 或 v2 的 `mullvad-exclusions` 成员身份。控制面、STUN、DERP 与 P2P UDP 直接走物理网卡。
- 跨网络直连使用 NAT 映射的公网 IPv4 端点，也可在 `on` 或 `underlay` 模式下使用双方可达的 IPv6 端点。Lockdown 放行发往本机固定 `services.tailscale.port` 的 UDP 包。将 `services.tailscale.relayServerPort` 设为正整数端口时，该 UDP 端口也为 Tailscale Peer Relay 保留并放行。设为 `""` 关闭 Peer Relay，`null` 表示由 Tailscale 自行管理该设置。
- `site-tailscale-routes.service` 让带 `0x80000/0xff0000` 标记的底层套接口优先查询 `main`。Tailnet 目标优先查询表 `52`。对于 `100.64.0.0/10`，表 `52` 未选路时还可使用 `main` 中的具体路由，从而到达物理链路上的 RFC 6598 子网。仅有默认路由时返回 `unreachable`。从物理链路收到的 CGNAT 源地址流量按连接状态过滤，允许已建立连接的回复、相关 ICMP 差错、DHCPv4 客户端和 Tailscale 监听端口继续接受防火墙检查。
- 其他设备将本机选为 Exit Node 时，其互联网流量与 PeerAPI 公共 DNS 查询进入本机透明分流、FakeIP 与 Lockdown 保护路径。

```sh
tailscale status
sudo mullvad-exclude tailscale netcheck
tailscale ping <peer-name-or-ip>
journalctl -u tailscaled -u site-tailscale-routes -b
```

## Docker 与 Compose

同时启用 Docker 与 `site.network.enable` 时，默认 bridge 直接使用 `169.254.53.53`，自建/Compose bridge 使用 `127.0.0.11` 解析服务名并将外部查询转交宿主。`site-container-network.service` 同步网桥路由表 `64500`（优先级 `94`），再按同步完成的拓扑更新 `inet site_containers`、DNS 和本地访问的网桥集合及 IPv6 邻居发现规则。

Docker 清理网络可能与网关地址或路由更新同时发生。写入失败时，服务只在确认失败目标已消失或改变后重新采集拓扑，保留其他网桥的路由和保护规则。每轮最多尝试三次，权限、配置错误或持续失败会使服务报错退出。

同一服务创建 `site-direct` 网络。加入该网络的容器直接走物理网卡，使用 `network-exclude dns` 管理的解析器。

```sh
docker run --rm --network site-direct IMAGE COMMAND
systemctl status site-container-network docker
sudo nft list table inet site_containers
```

## 时间同步与 Lockdown 运行边界

laptop 与 VPS 均使用 `chrony` 经 [nts-servers.nix](../lib/nts-servers.nix) 执行 NTS 认证校时（状态保存在 `/var/lib/chrony`，通过 `chronyc sources` 与 `chronyc authdata` 查看）。

启用 `site.network.enable` 时，`site-network-prepare.service` 先在 `/var/lib/site-network` 准备 WireGuard 密钥与 Mullvad 设置，随后启动早期阻断服务 `mullvad-early-boot-blocking.service` 和 `mullvad-daemon.service`。守护进程处理已有 `settings.json` 的 schema 迁移。`site-network-connect.service` 通过 Mullvad CLI 开启 Lockdown、阻断 LAN 并将本地隧道 MTU 设为 1280。宿主路由规则占用低数值优先级（80–101），守护进程在优先级 32764/32765 管理自身的兜底捕获规则。
