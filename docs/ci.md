# 自动更新、验收与缓存发布

[ci.yml](../.github/workflows/ci.yml) 与 [update.yml](../.github/workflows/update.yml) 分别通过闭环 Composite Action [infra/actions/verify](../infra/actions/verify/action.yml)、[infra/actions/update](../infra/actions/update/action.yml) 及执行器 `infra#ci`（`nix-ci`），按 [nix/ci.nix](../nix/ci.nix)（由 [infra/nix/ci.nix](../infra/nix/ci.nix) 的 `mkManifest` 构造）声明的 `laptop` 与 `remote` 两个范围完成清单求值、分组构建、VM 验收、签名缓存增量发布与依赖自动推进，共用流水线并发组 `nixos-pipeline`。

## 触发入口与故障排障

### 工作流入口

| 入口 | 对应 Action | 行为 |
| --- | --- | --- |
| `push` 到 `master` | `./infra/actions/verify` | 分别验证 `laptop` 和 `remote`，构建期间由独立旁路容器增量发布签名缓存 |
| 手动运行 `Verify and cache` | `./infra/actions/verify` | 可选 `laptop`、`remote` 或 `all`；在 `master` 分支运行时传入签名密钥同步发布缓存 |
| 定时或手动运行 `Update flake inputs` | `./infra/actions/update` | 按 `nix/ci.nix` 的 `update.targets` 先更新并验证 `remote`（根 `flake.lock`），合并后再以最新 `master` 为基线更新 `laptop`（同步推进 `infra/flake.lock` 的共享 `nixpkgs` 与根 `flake.lock` 的桌面输入）；无实质锁变更时直接退出 |
| 定时或手动运行 `Check remote rule sets` | [rule-sets.yml](../.github/workflows/rule-sets.yml) | 独立于构建并发锁，每日定时将 `purposes.toml` 声明的全部 `sing-box` 与 `Shadowrocket` 远程规则集映射至上游 GitHub `raw.githubusercontent.com` 源站拉取，执行原生编译、正则与语法校验 |

候选仅在包含受管锁文件白名单（`update.allowedLockfiles`）内的实质输入变更（且不全为 `ignoreOnlyInputs` 声明的纯规则快照变化）时进入构建验证。验证与可选 `preflight` 钩子通过后，`nix-ci update merge` 先核对远端 `refs/heads/master`：若已等于当前 `head`（前次推送合并已完成）则幂等确认合并提交并清理残留临时分支；若仍等于候选基线 `base` 则推送候选分支、创建附带验证运行链接的 PR、调用非强制 `force=false` 原子快进合并并清理临时分支；若 `master` 已前进到其他提交则记录原因并以退出码 `0` 结束。合并确认后执行可选 `release` 钩子。

### 故障定位与诊断制品

每次验证或实质更新运行结束均输出 Markdown Step Summary，并归档保留 7 天的诊断制品（`diagnostics-<scope>[-<host>]-<attempt>` 或 `diagnostics-update-<scope>[-<host>]-<attempt>`）：

| 记录路径 | 排查用途 |
| --- | --- |
| Summary、`manifest.json`、`timings.jsonl` | 清单任务组定义、各阶段墙钟耗时、来源归类（`executed` / `cache restored` / `local reuse` / `concurrent reuse` / `skipped` / `failed`）与检查点等待时间 |
| `logs/<pass>/<group>/<attempt>.log` | 普通检查与 VM 的完整构建及串口控制台输出 |
| `evaluation.jsonl` | `nix-eval-jobs` 逐项求值的 derivation、输出路径、耗时与报错详情 |
| `publication-paths.jsonl`、`published-paths.json`、`publisher.log`、`cache/status.json` | 本地签名验签命中/排除统计、已上传对象清单、NAR 体积及旁路发布容器状态 |
| `resources.jsonl`、`oom-*.log`、`oranc.log`、`monitor.log` | CPU/内存/swap/磁盘采样、容器 cgroup 内存峰值与 `oom_kill` 计数及本地缓存代理请求日志 |
| `vm/<pass>/<check>/<attempt>/` | VM 测试导出的截图、OCR 记录、分阶段流量统计、应用工作流状态与失败现场 |

同一构建组内首次出现失败 derivation 时立即在 Actions 页面发出 `::error::` 标注，同组其余独立构建继续运行以保留可复用的成功产物；该组结束后 `run-groups` 停止进入后续构建组。已完成组的顶层输出路径软链暴露在容器 `/ci/jobs/<名称>` 下供后续交付钩子读取，`nix-ci report verify` 按 derivation 路径核对清单全部目标在最新一次尝试中均成功完成。

## 容器隔离与执行顺序

两条工作流均运行在**单租户可信触发器模型**下：仅响应仓库受保护分支 `master` 的 `push`、定时 `schedule` 与维护者手动触发的 `workflow_dispatch`，从不面向外部不受信任的 `pull_request` 执行工作区代码。在此前提下，将构建容器与缓存发布旁路容器拆分属于**运行卫生与资源配额隔离**——为后台并发 `oranc push` 单独设定 `1536m` 内存上限，并避免注册表写凭据、缓存签名私钥或 GitHub 令牌进入普通 `nix build`/VM 测试子进程环境变量与诊断日志，而非在同一宿主机 Docker 守护进程上充当抵御恶意构建代码的硬安全沙箱。

每次运行按 `${RUNNER_TEMP}/nix-ci-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}` 分配独立状态目录、Docker 卷与容器名，并在 Ubuntu Runner 上清理冗余 SDK 目录、挂载 `8 GiB` swap、以脱离步骤进程树的守护会话持续采集宿主与容器资源，运行结束时自动排空采样、卸载 swap 并销毁容器与 `/nix` 卷：
- **构建容器 `nix-ci-<run>-<attempt>`**：只读挂载产品工作树 `/workspace:ro` 与公共基础设施 `/infra:ro`，注入 `--ulimit nofile=65536:1048576`，以单用户容器配置 `NIX_USER_CONF_FILES=/ci/nix.conf`（`sandbox = false`、`max-jobs = 1`、`require-sigs = true`，区别于多用户主机守护进程配置）和含 `access-tokens = github.com=<GITHUB_TOKEN>` 的 `NIX_CONFIG` 运行 Nix；通过 `127.0.0.2:37515` 本地 `oranc` 代理（凭据存于 Runner 侧生成并在 `teardown` 删除的 `0600` `/ci/oranc.netrc`）读取缓存，容器自身不持有 `ORANC_PASSWORD` 或 `ORANC_SIGNING_KEY`；`GITHUB_TOKEN` 与提交元数据仅在 `exec-hook`（`pre-check`、`preflight`、`release`）进程中传入，`GH_TOKEN` 仅传入 `merge-candidate`（`nix-ci update merge`）临时容器；
- **缓存初始化与发布旁路容器 `nix-ci-publisher-<run>-<attempt>`**：仅在提供非空 `signing-key` 且声明缓存发布时启用，`ORANC_USERNAME`、`ORANC_PASSWORD` 与 `ORANC_SIGNING_KEY` 仅注入 `setup-cache` 一次性初始化容器及常驻发布旁路容器（限制内存上限 `1536m`，共享 `/nix` 卷并通过 `/ci/cache` 目录消费构建队列）。

| 阶段 | 内容 |
| --- | --- |
| 准备与启动缓存 | 磁盘清理、swap/KVM/Nix 卷初始化，按 `infra#oranc.outPath` 恢复或构建 `oranc` 闭包（`master` 未命中且归档不超过 `512 MiB` 时写回 Actions Cache） |
| 缓存代理与清单求值 | 在 `127.0.0.2:37515` 启动本地 `oranc` 读取代理，运行 `nix-ci evaluate` 生成 `manifest.json`，完成目标缓存初始化与 `nix-ci cache configure-client` 连通性探测后执行 `pre-check`（`lint`、按作用域选择 `nixpkgs` 或 `nixpkgs-remote` 的 `tests.integration.cache`、`tests.integration.updates`，以及 `laptop` 作用域的 `tests.integration.rule_sets`） |
| `laptop` 执行组 | `nix-ci run-groups` 依次构建 `private`、`dependencies`（含 `lint`、领域检查与未命中缓存 VM 的 `.driver` 准备目标），完成 `publish-dependencies` 检查点后按 `maxJobs = 1` 顺序执行 `vm-network-backup`（`vm-network-dns`、`vm-network`、`vm-backup`、`vm-files`）、`vm-desktop`（`vm-desktop-sway`、`vm-desktop-plasma`）、`vm-applications`（`vm-applications-sway`、`vm-applications-plasma`） |
| `remote` 执行组 | 先构建无 KVM 需求的 `dependencies`，当 `vm-vps` 未命中缓存时在 `kvm = true` 组构建 `vm-vps-driver`（含 `vpsBootstrap` BIOS/UEFI 磁盘镜像）并以 `maxJobs = 1` 执行 `vm-vps` |
| 汇总、交付与收尾 | 核对必需目标、排空 `publish-results` 检查点、（`update` 下执行 `preflight` 与 PR 原子快进、）运行可选 `release` 钩子、采集内核/OOM 日志、输出 Summary 并上传诊断制品 |

## 首次启用步骤

1. 在公开仓库 **Settings → Actions → General** 允许 GitHub 官方 Actions，并勾选允许工作流创建与批准 PR。
2. 按 [构建缓存签名密钥](cache.md#签名密钥管理) 生成密钥对，将公钥写入 `infra/nix/cache-identity.json`，私钥写入仓库 Actions Secret `NIX_CACHE_SIGNING_KEY`。
3. 推送或手动在 `master` 运行一次 **Verify and cache**：首次发布会自动创建 GHCR 缓存 package、写入 `nix-cache-info`，并默认启用 `Inherit access from source repository`（源仓库自动具备管理与写入权限）。
4. 若新建缓存 package 默认可见性为私有，打开 GitHub **Packages → 缓存 package → Package settings** 将可见性设为 **Public**，供外部客户端匿名读取。
