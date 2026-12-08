# 自动更新、验收与缓存发布

[ci.yml](../.github/workflows/ci.yml) 与 [update.yml](../.github/workflows/update.yml) 分别调用同仓可复用工作流 [reusable-verify.yml](../.github/workflows/reusable-verify.yml)、[reusable-update.yml](../.github/workflows/reusable-update.yml) 及执行器 `infra#ci`（`nix-ci`）与 [runner.sh](../infra/ci/runner.sh)，按 [nix/ci.nix](../nix/ci.nix)（调用 [infra/nix/ci.nix](../infra/nix/ci.nix) 的 `infra.lib.ci.mkProject` 构造 `outputs.lib.ci`）声明的 `laptop` 与 `remote` 两个作用域和三条独立更新通道，完成三阶段分布式求值构建、并行 VM 验收、签名缓存增量发布与依赖自动推进，共用流水线并发组 `nixos-pipeline`。

本地可通过 `nix run ./infra#ci -- explain`（或传入 `--json` 读取 `outputs.lib.ci.metadata`）查看当前仓库的作用域、执行组、缓存策略、更新通道、Flake 输入归类及判定规则。

## 触发入口与更新通道

### 工作流入口

| 入口 | 可复用工作流 / 脚本 | 行为 |
| --- | --- | --- |
| `push` 到 `master` | `reusable-verify.yml` | 并行验证 `remote` 与 `laptop` 两个作用域，构建与 VM 验收期间由独立旁路容器增量发布可再分发签名缓存 |
| 手动运行 `Verify and cache` | `reusable-verify.yml` | 可选 `all`、`laptop` 或 `remote`；在默认分支运行时注入签名密钥同步发布缓存 |
| 定时或手动运行 `Update flake inputs` | `reusable-update.yml` | 可选 `all`、`remote`、`laptop-addons` 或 `laptop-base`；按 `remote` → `laptop-addons` → `laptop-base` 顺序依次以最新默认分支为基线推进锁文件、验证并快进合并；无实质锁变更时直接退出 |
| 定时或手动运行 `Check remote rule sets` | [rule-sets.yml](../.github/workflows/rule-sets.yml) | 每日独立检查 VPS 客户端订阅引用的远程规则集，将 `purposes.toml` 中的 jsDelivr GitHub 地址映射到上游源站，验证 sing-box 规则集的可编译性、正则及 Shadowrocket 规则语法 |

### 独立更新通道与快进合并规则

`outputs.lib.ci.update` 将根仓库与 `./infra` 子 flake 的输入划分为三类：

- **三条自动更新通道（`update.lanes`）**：
  - `remote`（验证作用域 `remote`，锁文件 `flake.lock`）：推进 `nixpkgs-remote`、`colmena`、`cloudflare-ips-v4`、`cloudflare-ips-v6`；
  - `laptop-addons`（验证作用域 `laptop`，锁文件 `flake.lock`）：推进 `arkenfox-userjs`、`reproducible-violentmonkey`、`catppuccin-fcitx5`、`nix-index-database`、`sing-box-geosite`、`sing-box-geoip`，其中 `sing-box-geosite` 与 `sing-box-geoip` 列入 `ignoreOnlyInputs`（仅这两项规则快照变化时不单独触发整套构建，随同通道其他输入一并验证合入）；
  - `laptop-base`（验证作用域 `laptop`，锁文件 `infra/flake.lock` + `flake.lock`）：先推进 `./infra` 子 flake 的 `nixpkgs`，再同步推进根仓 `infra`、`home-manager` 与 `nixos-hardware`；
- **跟随输入（followed inputs）**：如根仓 `nixpkgs` 跟随 `infra/nixpkgs`，随目标输入自动同步；
- **按需手动输入（`manualInputs` 与 `subflakeManualInputs."./infra"`）**：根仓 `disko`、`impermanence`、`lanzaboote`、`sops-nix` 与 `./infra` 的 `treefmt-nix`、`oranc`，不纳入定时自动推进。

`nix-ci update prepare` 仅在通道受管锁文件白名单内产生非 `ignoreOnlyInputs` 的实质锁变更时生成候选提交及 `update/candidate.bundle`。全部三阶段验证与可选 `preflight` 钩子通过后，`nix-ci update merge` 核对远端默认分支（`refs/heads/master`）：

- 若远端已等于当前候选 `head`（前次推送合并已完成），则幂等确认合并提交并清理残留临时分支；
- 若远端仍等于候选基线 `base`，则推送候选分支（`automation/flake-update-<lane>-*`）、创建附带验证运行链接的 PR、调用 `force=false` 原子快进默认分支并清理临时分支，随后执行可选 `release` 钩子与 `export-job` 制品上传；
- 若验证期间默认分支已前进到其他提交（既非 `base` 也非 `head`），则拒绝过期候选、向 `GITHUB_STEP_SUMMARY` 写入过期基线告警、关闭已创建的临时 PR/分支并以**非零状态退出**，由维护者或下一轮调度基于最新基线重跑对应通道。

## 三阶段分布式流水线与容器隔离

### 单租户信任边界与容器配额

两条工作流均运行在**单租户可信触发器模型**下：仅响应受保护默认分支 `master` 的 `push`、定时 `schedule` 与维护者手动触发的 `workflow_dispatch`，从不面向外部不受信任的 `pull_request` 执行工作区代码。在此前提下，将构建容器与缓存发布旁路容器拆分属于**运行卫生与资源配额隔离**——为后台并发 `oranc push` 单独设定 `1536m` 内存上限，并避免注册表写凭据、缓存签名私钥或 GitHub 令牌进入普通 `nix build`/VM 测试子进程环境变量与诊断日志，而非在同一宿主机 Docker 守护进程上充当抵御恶意构建代码的硬安全沙箱。

每个阶段 Runner 按 `${RUNNER_TEMP}/nix-ci-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}` 分配独立状态目录、Docker 卷与容器名，按需（仅在目标作用域存在 `vmGroups` 或 `driverKvm = true` 时）清理 Ubuntu Runner 冗余 SDK 目录、挂载 `8 GiB` swap 与 `/dev/kvm`，以守护会话持续采样宿主与容器资源，并在阶段结束 `teardown` 时自动排空采样、卸载 swap、销毁容器与 `/nix` 卷并汇总诊断目录：

- **构建容器 `nix-ci-<run>-<attempt>`**：挂载 `/nix` 卷、只读工作树 `/workspace:ro`（通过 `.#lib.ci.tools.<system>.{oranc,ci-tools}` 解析并构建基础设施工具；外部仓库 `init --update` 通过只读挂载的 `path:/infra` 直接引导 `ci-tools`）、`/ci`、`/build`、`/oranc-cache` 与 `/root/.gitconfig:ro`，注入 `--ulimit nofile=65536:1048576`，以单用户容器配置 `NIX_USER_CONF_FILES=/ci/nix.conf`（`sandbox = false`、`max-jobs = 1`、`require-sigs = true`）和含 `access-tokens = github.com=<GITHUB_TOKEN>` 的 `NIX_CONFIG` 运行 Nix；通过 `127.0.0.2:37515` 本地 `oranc` 代理（凭据存于 Runner 侧生成并在 `teardown` 删除的 `0600` `/ci/oranc.netrc`）读取缓存，容器自身不持有 `ORANC_PASSWORD` 或 `ORANC_SIGNING_KEY`；`GITHUB_TOKEN` 仅传入 `exec-hook`（`pre-check`、`preflight`、`release`），`GH_TOKEN` 仅在 Stage 3 宿主 `merge-candidate`（`nix-ci update merge`）步骤注入；
- **缓存初始化与发布旁路容器 `nix-ci-publisher-<run>-<attempt>`**：仅在默认分支且提供非空 `signing-key` 时启用，`ORANC_USERNAME`、`ORANC_PASSWORD` 与 `ORANC_SIGNING_KEY` 仅注入 `setup-cache` 一次性初始化容器及常驻发布旁路容器（内存上限 `1536m`，共享 `/nix` 卷并通过 `/ci/cache` 目录消费构建队列）。

### 三阶段执行编排（`build` → `vm` → `finalize`）

| 阶段 | Runner 职责与缓存流转 |
| --- | --- |
| Stage 1：`build` | 初始化环境并恢复/构建 `oranc` bootstrap 缓存（默认分支未命中且归档不超过 `512 MiB` 时回写 Actions Cache）；通过 `start-runtime` 启动 `127.0.0.2:37515` 本地 `oranc` 代理、构建 `ci-tools`、运行 `nix-ci evaluate` 生成 `manifest.json` 并配置目标缓存；执行 `pre-check`；运行 `nix-ci run-groups --mode non-vm` 构建全部非 VM 执行组（`laptop` 依次构建 `private`（`cachePolicy.privateBuilds`）、`dependencies`（含系统、开发 shell、`lint` 与领域检查）及 `driverKvm = true` 的 `drivers`（各 VM `.driver`）；`remote` 构建 `dependencies` 及 `driverKvm = true` 的 `vm-vps-driver`）并由旁路容器流式发布可再分发签名缓存；调用 `nix-ci plan-vms` 探测本地 `/nix/store` 与远程 substituters，已命中缓存的 VM 组记录为 `cache restored` 并动态移出待执行矩阵；将轻量协调目录（`infra/`、`infra-rev`、`manifest.json`、`timings.jsonl`、`evaluation.jsonl`，更新模式下另含 `update/candidate.bundle` 与 `update/update.json`，不含任何 `/nix/store` NAR 载荷）上传为保留 1 天的运行内传输制品 |
| Stage 2：`vm`（并行矩阵） | 仅在 `has-vms == 'true'` 时启动，以 `fail-fast: false` 为每个未命中的 VM 组分配独立 Ubuntu KVM Runner 并行执行（`laptop` 定义 `vm-network-local`、`vm-network-overlay`、`vm-boot-persist`、`vm-sway`、`vm-backup`、`vm-files` 六个独立单 VM 组；`remote` 定义 `vm-vps`）。各 Runner 下载 Stage 1 轻量传输制品（直接复用其中的 `infra/ci/runner.sh`；更新模式下先通过 `nix-ci update apply` 校验并检出 `update/candidate.bundle`），通过 `start-runtime --skip-initialize` 配置 Nix substituters，随后运行 `nix-ci instantiate --group <group>` 在全新 `/nix/store` 中按需实例化本组 `.drv` 图并核对 derivation 一致性，启动限定于该组的旁路发布器（`nix-ci cache start --group <group>`），以 `maxJobs = 1` 执行所属单 VM 组（从 `oranc`/公共缓存直接替代可再分发依赖，仅在本地拼装 `preferLocalBuild` 单元、受限包与 `kvm` 磁盘镜像）并将可再分发测试结果签名发布至 GHCR 缓存，最后上传该组的 `timings` 片段与 7 天诊断制品 |
| Stage 3：`finalize` | 下载 Stage 1 传输制品与 Stage 2 各 VM 组的 `timings` 片段，调用 `nix-ci report merge-timings` 合并分布式耗时记录，运行 `nix-ci report verify` 核对 `manifest.json` 全部必需 derivation 均已完成，生成统一的 Markdown Step Summary（`nix-ci report summary`）；在声明了 `preflight`、`release` 或 `export-job` 时，通过 `start-runtime --read-only --prepare-exports` 配置只读缓存并运行 `nix-ci prepare-exports`（优先通过 `--max-jobs 0` 从缓存直接替代可再分发导出目标，仅对排除在公共缓存外的导出目标按需实例化 `.drv` 并构建，统一软链至 `/ci/jobs/<名称>`），依次完成 `preflight`、`nix-ci update merge`、`release` 与导出制品上传 |

同一构建组内首次出现失败 derivation 时立即在 Actions 页面发出 `::error::` 标注，同组其余独立构建继续运行以保留可复用的成功产物。

### 故障定位与制品命名

每次运行输出统一 Step Summary，并按职责生成保留 1 天的运行内协调制品与保留 7 天的诊断制品（`ci.yml` 默认前缀分别为 `diagnostics-remote` 与 `diagnostics-laptop-laptop2`；`update.yml` 前缀为 `diagnostics-update-<lane>`）：

- **7 天诊断制品**：Stage 1 上传 `<prefix>-build-<attempt>`，Stage 2 每个实际执行的 VM 组上传 `<prefix>-<group>-<attempt>`（如 `diagnostics-laptop-laptop2-vm-network-local-1`、`diagnostics-update-remote-vm-vps-1`）；
- **1 天运行内传输与计时制品**：Stage 1 上传 `transfer.<prefix>.attempt-<attempt>`，Stage 2 各 VM 组上传 `timings.<prefix>.attempt-<attempt>.<group>`。

| 诊断制品内路径 | 排查用途 |
| --- | --- |
| Summary、`manifest.json`、`timings.jsonl` | 清单任务组定义、跨阶段墙钟耗时、来源归类（`executed` / `cache restored` / `local reuse` / `concurrent reuse` / `skipped` / `failed`）与检查点等待时间 |
| `logs/<pass>/<group>/<attempt>.log` | Stage 1 构建组与 Stage 2 单 VM 组的完整构建及串口控制台输出 |
| `evaluation.jsonl` | Stage 1 `nix-eval-jobs` 逐项求值的 derivation、输出路径、耗时与报错详情 |
| `publication-paths.jsonl`、`published-paths.json`、`publisher.log`、`cache/status.json` | 本地签名验签命中/排除统计、已上传对象清单、NAR 体积及旁路发布容器状态 |
| `resources.jsonl`、`oom-*.log`、`oranc.log`、`monitor.log` | CPU/内存/swap/磁盘采样、容器 cgroup 内存峰值与 `oom_kill` 计数及本地缓存代理请求日志 |
| `vm/<pass>/<check>/<attempt>/` | VM 测试导出的截图、OCR 记录、分阶段流量统计、应用工作流状态与失败现场 |
| `update/` | 更新工作流候选提交元数据 `update.json` 与离线复现包 `candidate.bundle` |

## 首次启用步骤

1. 在公开仓库 **Settings → Actions → General** 允许 GitHub 官方 Actions，并勾选允许工作流创建与批准 PR。
2. 按 [构建缓存签名密钥](cache.md#签名密钥管理) 生成密钥对，将公钥写入 `infra/nix/cache-identity.json`，私钥写入仓库 Actions Secret `NIX_CACHE_SIGNING_KEY`。
3. 推送或手动在 `master` 运行一次 **Verify and cache**：首次发布会自动创建 GHCR 缓存 package、写入 `nix-cache-info`，并默认启用 `Inherit access from source repository`（源仓库自动具备管理与写入权限）。
4. 若新建缓存 package 默认可见性为私有，打开 GitHub **Packages → 缓存 package → Package settings** 将可见性设为 **Public**，供外部客户端匿名读取。
