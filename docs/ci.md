# 自动更新、验收与缓存发布

[ci.yml](../.github/workflows/ci.yml) 调用 [reusable-verify.yml](../.github/workflows/reusable-verify.yml) 验证当前提交。[update.yml](../.github/workflows/update.yml) 调用 [reusable-update.yml](../.github/workflows/reusable-update.yml) 验证锁文件更新候选。两者共用并发组 `nixos-pipeline`、[runner.sh](../infra/ci/runner.sh) 和 `nix-ci`。

两个可复用工作流通过 [bootstrap.sh](../infra/ci/bootstrap.sh) 定位 Runner。本仓直接使用工作树中的 `infra/`。跨仓调用时先将本仓的 `infra/` 稀疏检出到 `$RUNNER_TEMP/nix-ci-infra`，再由脚本根据调用方 `flake.lock` 选择带兼容 Runner 的锁定修订。更新候选生成后，`runner.sh sync-infra` 按候选锁重新选择。锁定修订不可用时回到默认分支并输出提示。

在仓库根目录运行 `nix run ./infra#ci -- explain` 查看作用域、执行组、缓存策略、更新通道和输入归属。加 `--json` 可读取 `outputs.lib.ci.metadata`。[项目清单](../nix/ci.nix) 由 [infra.lib.ci.mkProject](../infra/nix/ci.nix) 生成。

## 触发入口与更新通道

### 工作流入口

| 入口 | 可复用工作流 / 脚本 | 行为 |
| --- | --- | --- |
| `push` 到 `master` | `reusable-verify.yml` | 并行验证 `remote` 与 `laptop` 两个作用域，构建与 VM 验收期间由 `nix-ci` 在构建进程内增量发布可再分发签名缓存 |
| 手动运行 `Verify and cache` | `reusable-verify.yml` | 可选 `all`、`laptop` 或 `remote`。在默认分支运行时可签名发布缓存 |
| 定时或手动运行 `Update flake inputs` | `reusable-update.yml` | 仅在默认分支运行。手动可选单个通道。定时或选择 `all` 时按 `remote` → `laptop-addons` → `laptop-base` 依次从最新默认分支准备候选 |
| 定时或手动运行 `Check remote rule sets` | [rule-sets.yml](../.github/workflows/rule-sets.yml) | 独立检查远程规则源，将 `purposes.toml` 中的 jsDelivr GitHub 地址映射到上游源站，验证 sing-box 编译、正则及 Shadowrocket 语法 |

**只有本仓库的三个更新通道显式传入 `upgrade: true`。** `remote` 使用 `remote` 作用域，两个 laptop 通道都使用 `laptop` 作用域。手动和定时更新执行同一套判定。本地 `checks.*`、`nix-ci verify`、`Verify and cache` 和独立规则源检查保持严格。可复用工作流的 `upgrade` 默认为 `false`。

每个通道默认要求全部目标通过，只有明确声明的行为差异可以告警。两个 laptop 通道都必须构建真实的 `laptop2` 系统、Home Manager 和开发环境。独立在线检查发现规则源下载失败或客户端不兼容可告警，候选实际使用的规则快照仍须编译和验证。`laptop` 与 `remote` 分别锁定各自的 `nixpkgs` 与 `nixpkgs-remote` 输入，因此两个作用域（含 `laptop-base` 更新通道）都要求跨版本协议检查 `vps` 通过，确保客户端与服务端包集独立推进时始终保持协议兼容；`remote` 还须通过 `vm-vps`。第三方预编译缓存源（如兄弟仓库独立锁定的上游二进制缓存输入）按缓存命中需求保持各自独立的 `nixpkgs` 锁定。

格式与一般静态检查、部分界面表现、缓存复用效率、耗时统计和诊断展示可告警。同一服务出现告警后，访问控制、数据恢复等必过行为仍须独立验证。未声明的失败、未显式放行的 `unittest` 跳过、夹具失效、整体超时或缺少必过证据都会阻止合并。具体边界见[检查入口](validation.md#检查入口)和 [VM 场景](validation.md#vm-场景的分工)。

### 独立更新通道与快进合并规则

更新通道声明输入归属、验证作用域和锁文件范围；根 `flake.lock` 与 `./infra/flake.lock` 的共享直接输入在求值阶段强制校验修订与 `narHash` 一致，多目标锁文件更新中途失败时完整回滚工作树。下游仓库更新 `core`（`?dir=infra`）输入时对比新旧 `infra/` 子树内容（含 `infra/flake.lock`），若 `infra/` 子树无变化则直接跳过无效锁提交，并将每日定时更新顺延至本仓晚间流水线完成之后（`01:17 UTC` / `01:47 UTC`）。`ignoreOnlyInputs` 中的输入随同通道其他输入的实质变更一并合入。跟随输入随目标推进，手动输入由维护者单独更新。

`nix-ci update prepare` 只在通道允许的锁文件内出现实质变更时生成候选提交和 `update/candidate.bundle`。例如 `laptop-addons` 只有 GeoIP、Geosite 快照变化时直接结束。全部必过项和可选 `preflight` 通过后，`nix-ci update merge` 核对远端 `refs/heads/master`。

- 远端仍在候选基线 `base` 时，推送 `automation/flake-update-<lane>-*` 临时分支，创建（或复用仍处于 `OPEN` 状态的同分支 PR，拒绝复用已 `CLOSED` 的历史 PR）附带验证链接与本次触发软告警（`warnings`）摘要的 PR，以 `force=false` 原子快进默认分支并清理临时分支。
- 远端已在候选 `head` 时，核对 PR 合并状态。远端继续前进时，拉取目标分支历史，用 `git merge-base --is-ancestor` 确认候选是否已包含在当前提交中。若已包含，复用匹配的已合并 PR，关闭同一分支和候选提交的重复开放 PR，清理残留候选分支，返回 `merged=true` 和原候选 SHA。快进请求与其他推送发生竞争时也执行此检查。
- 若目标分支已偏离基线且未包含候选，则写入 `merged=false` 和远端 SHA，以非零状态退出。从新基线重跑对应通道即可。Stage 2 在启动 KVM 组前也检查目标分支能否快进到候选，或是否已包含该候选。

## 三阶段分布式流水线与容器隔离

### 单租户信任边界与构建用户

工作流只处理默认分支的推送、定时任务和维护者手动触发的运行，不设置 `pull_request` 触发器。每个 Runner 在同一构建容器内执行 Nix 构建、缓存代理和增量发布，仅适用于可信工作区。

各阶段使用独立的 `${RUNNER_TEMP}/nix-ci-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}` 状态目录、Docker 卷和容器。Runner 统一清理冗余大体积 SDK 并挂载 8 GiB swap，具备 `/dev/kvm` 时直通给容器。Runner 持续采样资源，`teardown` 汇总诊断、卸载 swap 并销毁容器和 `/nix` 卷。

构建容器以只读方式挂载工作树 `/workspace` 和 Git 配置，另挂载 `/nix`、`/ci`、`/build` 和 `/oranc-cache`。文件描述符限制为 `nofile=65536:1048576`。`NIX_USER_CONF_FILES=/ci/nix.conf` 配置 `build-users-group = nixbld`、`sandbox = false`、`max-jobs = 1`、`require-sigs = true`。`NIX_CONFIG` 提供 GitHub 输入访问令牌。本地 `oranc` 代理监听 `127.0.0.2:37515`，读取缓存所需的 `/ci/oranc.netrc` 权限为 `0600`，结束时删除。

Runner 启动后检查容器的 `/etc/group` 中 `nixbld` 有成员。只有默认分支具备签名密钥时才初始化并发布缓存。每次调用 `nix-ci cache initialize`、`run-groups --publish` 或 `build --publish` 都通过标准输入在容器内写入独立的 `0600 root:root` 文件 `/ci/cache/signing-key.once`。以 root 运行的 `nix-ci` 在读密钥前核验 Nix 实际配置的构建用户组，读完立即删除文件。只有短时运行的 `oranc push` 子进程接收 `ORANC_SIGNING_KEY` 环境变量。工作流单独向钩子传入 `GITHUB_TOKEN`，在最终合并步骤向宿主命令传入 `GH_TOKEN`。

### 三阶段执行编排（`build` → `vm` → `finalize`）

| 阶段 | Runner 职责与缓存流转 |
| --- | --- |
| Stage 1 `build` | 恢复或构建 `oranc`，启动代理并构建 `ci-tools`。`nix-ci evaluate` 生成清单，配置缓存后执行 `pre-check` 和 `run-groups --mode non-vm --plan-vms /ci/vm-plan.json`。laptop 构建 `private`、`dependencies` 和 `drivers`，remote 构建 `dependencies` 和 `vm-vps-driver`。VM 规划将仍需执行的组交给下一阶段 |
| Stage 2 `vm` | 每个未命中组使用独立 KVM Runner，矩阵设置 `fail-fast: false`。更新时先校验并检出候选 bundle，再用 `nix-ci instantiate --group <group>` 实例化本组并核对清单中的 `.drv`。按需恢复或构建依赖，用 `nix-ci build --group <group>` 以 `maxJobs = 1` 执行本组，上传计时片段和诊断 |
| Stage 3 `finalize` | 更新时先校验并检出候选。`nix-ci report merge-timings` 合并记录，`nix-ci report verify` 核验必过目标，`nix-ci report summary` 生成摘要。验收通过后按配置执行合并前检查、合并和合并后发布或导出 |

阶段间传递 `infra/`、`infra-rev`、`manifest.json`、`evaluation.jsonl` 和 `timings.jsonl`。更新时还传递 `update/` 下的候选记录和 bundle。传输制品不含 NAR。`oranc` 的启动缓存单独使用 `signed-v2-*` Actions Cache：默认分支未命中且归档不超过 512 MiB 时，在断网容器中通过一次性文件和 `nix store sign --key-file` 签名，删除密钥并核验整个 closure 的签名后回写归档。恢复阶段保持 Nix 签名校验。

启用发布时，Stage 1 的后台线程覆盖非 VM 组和 VM 规划（含回退补建的 `.driver`），Stage 2 仅处理当前 VM 组。两阶段退出时都在 `finally` 中停用构建钩子、停止后台线程，并在 12 分钟内核对有效输出、排空待上传路径。检查点分别为 `publish-dependencies` 和 `publish-<group>`。构建成功后排空失败或超时会使任务失败。构建失败时仍尝试发布已完成的路径，保留原始构建错误。重试目标按累计真实构建时间归因。

声明告警的检查统一采用单一底层执行 derivation（`rawCheck`），在输出目录写入 `upgrade-result.json`；严格 `checks.*` 以零构建开销的本地 `runCommandLocal` 门禁校验 `warnings == []`，使 `update.yml`、`ci.yml` 与本地构建 100% 共享同一套执行产物与二进制缓存。更新工作流用 `nix-ci evaluate --upgrade` 读取 `lib.ci.upgradeScopes`，执行器将结果记入 `timings.jsonl`，按初始求值、候选、阶段和每组最新一次构建核对作业名、`.drv`、输出路径及允许的告警。两个作用域都须有缓存和更新流程的前置检查结果，laptop 还须有在线规则检查结果。

VM 组只有在全部输出已可用时才能移出矩阵。远端命中须实际恢复并通过 Nix 签名和内容校验。升级时，本地或并发复用的 VM 和声明告警的检查还会运行 `nix-store --verify-path`。恢复后照常读取验收结果。缓存无法恢复时可转入构建，结果缺失、损坏、来源不明或与清单冲突时验收失败。

**缓存上传告警只适用于推送前已证实的直连故障。** 仅当目标 registry 的所有直连地址均返回连接被拒、网络不可达或主机不可达时，升级任务才停用该目标的读缓存并跳过实际上传。其他来源仍须通过原有校验。每批待发布路径都须通过本地内容校验和使用相同签名输入的 `oranc push --dry-run`。构建阶段与每个 VM 组分别核对完成回执，摘要标明 `dry run`，这些路径不计入已发布产物。已开始的推送返回非零、超时、鉴权或签名失败均阻止升级。

### 故障定位与制品命名

构建或 VM 作业失败时，先看该作业的 Step Summary 顶部。摘要按 `pass` 和 `phase` 分组，最新一次 `attempt` 失败时列出原因和日志路径。重试成功后可在构建组表中追溯旧记录。首次失败标注和 `build-error` 会立即发出，组内独立任务继续运行。

Nix 随后给出的具体原因写入 `timings.jsonl` 中 `build` 记录的可选字段 `diagnostic`。每次 `attempt` 的独立错误共享 8 KiB 摘录，超长时保留首尾并标记 `[truncated]`。若只有通用提示或摘录被截断，按 `log` 路径查看该作业诊断制品中的完整日志。

`finalize` 的升级摘要列出候选提交、通道、通过的目标与前置检查数、告警总数及对应作业和原因。写入页面失败时可在该步骤日志查看已验证的摘要。

`ci.yml` 使用前缀 `diagnostics-remote` 和 `diagnostics-laptop-laptop2`，`update.yml` 使用 `diagnostics-update-<lane>`。构建诊断 `<prefix>-build-<attempt>` 和 VM 诊断 `<prefix>-<group>-<attempt>` 保留 7 天。运行内交接用的 `transfer.<prefix>.attempt-<attempt>` 和 `timings.<prefix>.attempt-<attempt>.<group>` 保留 1 天。

| 诊断制品内路径 | 排查用途 |
| --- | --- |
| `manifest.json`、`timings.jsonl` | 对照清单查找对应组的最新 `attempt`、来源、`upgradeResult`、`evidence-error` 或 `evidence-missing`，按记录中的 `log` 和 `path` 定位现场 |
| `logs/<pass>/<group>/<attempt>.log` | Stage 1 构建组与 Stage 2 单 VM 组的完整构建及串口控制台输出 |
| `evaluation.jsonl` | Stage 1 `nix-eval-jobs` 逐项求值的 derivation、输出路径、耗时与报错详情 |
| `publication-paths.jsonl`、`published-paths.json`、`publisher.log`、`cache/status.json` | 本地签名验签命中/排除统计、已上传对象清单、NAR 体积及进程内发布器状态 |
| `resources.jsonl`、`oom-*.log`、`oranc.log`、`monitor.log` | CPU/内存/swap/磁盘采样、容器 cgroup 内存峰值与 `oom_kill` 计数及本地缓存代理请求日志 |
| `vm/<pass>/<check>/<attempt>/` | VM 测试导出的截图、OCR 记录、分阶段流量统计、应用工作流状态与失败现场 |
| `update/` | 更新工作流候选提交元数据 `update.json` 与 `candidate.bundle`，用于[复现候选检查](validation.md#完整验收与计时) |

## 首次启用步骤

1. 在公开仓库 **Settings → Actions → General** 允许 GitHub 官方 Actions，并勾选允许工作流创建与批准 PR。
2. 按 [构建缓存签名密钥](cache.md#ci-签名密钥管理) 生成密钥对，将公钥写入 `infra/nix/cache-identity.json`，私钥写入仓库 Actions Secret `NIX_CACHE_SIGNING_KEY`。
3. 推送或手动在 `master` 运行一次 **Verify and cache**。首次运行会自动初始化公开缓存 package（`*-cache`）与声明了私有层作用域的私有受限缓存 package（`*-cache-private`），写入 `nix-cache-info` 并将源仓库加入 **Manage Actions access**（`Write` 权限）。
4. 在 GitHub **Packages → Package settings** 核对可见性。将 `*-cache-private` 设为 **Private**，确认 **Manage Actions access** 中源仓库仍有 `Write` 权限。公开缓存 `*-cache` 设为 **Public** 供匿名读取。发布器通过带鉴权的 GitHub Packages REST API 核验私有包，只有明确返回 `visibility == "private"` 才会上传受限产物。首次运行若因此中止，调整设置后重新运行工作流。
