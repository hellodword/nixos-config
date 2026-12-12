# 桌面使用与排障

SDDM 登录界面使用 24 像素的 Breeze 光标。输入用户密码后进入默认的 Sway Wayland 会话。会话登录时加载用户配置并启动后台服务，退出时清理这些服务。

| 服务 | Sway 组件 |
| --- | --- |
| 状态栏 | Waybar |
| 通知 | Mako |
| 锁屏 | swaylock + swayidle |
| 显示器 | wdisplays + kanshi |
| 门户 | GTK 处理常规请求，wlr 负责截屏与屏幕共享，KWallet 提供 Secret 门户 |
| PolicyKit | KDE PolicyKit agent |
| 网络连接 | nm-applet |

Rofi 提供应用和命令入口。Firefox 默认打开 PDF。字体选择见[字体与缩放](#字体与缩放)，可写设置的位置见[本机配置](local-state.md)。

## 注销与电源操作

Sway 的 Super+Shift+P 打开电源菜单，也可运行 `desktop-power`。菜单提供 Log out、Reboot、Power off。执行前列出仍在运行的 Firefox、Chrome/Chromium、VS Code、Bitwarden 和 VirtualBox/QEMU 虚拟机，以应用名、进程数和 PID 展示；重启与关机还检查其他用户的虚拟机，以及正在执行或排队的备份、检查、恢复演练和仓库维护任务。

有上述工作时，关闭提示框，正常退出应用或等待任务结束，再次打开菜单。菜单不会结束这些进程，也不提供强制继续。检查通过后显示确认，默认选择 Cancel；确认执行前再次检查。进程检查用于提醒仍在运行的工作，不能判断文档是否已保存。重启与关机也遵守 logind 的 inhibitor。

Log out 通过 `swaymsg exit` 注销并返回 SDDM。Super+Shift+E 打开 Sway 原生退出确认。

注销会结束当前图形会话及其窗口，桌面专属服务、通知和 portal 随会话停止。系统服务和系统级备份任务不随图形注销停止。普通用户服务是否继续取决于其所属 target、其他登录会话和用户管理器生命周期；关闭桌面终端前，应将需要继续运行的任务放入适当的服务中。新桌面重新建立图形环境，应用的恢复能力由应用自身决定。

`desktop-health.service` 的停止期限为五秒。注销中断壁纸下载时，会话保留当前图片与下载尝试时间，下次登录恢复调度。

其他关机入口如何中断备份，以及遗留锁的处理，见[备份退出行为](backup.md#注销关机保护与陈旧锁恢复)。

## 锁屏与启动解锁

Sway 在空闲一分钟后锁屏，也可按 Super+semicolon 手动锁屏。两种方式均立即要求密码。锁屏使用本地的深蓝紫色几何渐变背景，按各屏幕布局裁切。

启动时由 Plymouth Breeze 显示 LUKS 解锁提示，主机需要在 initrd 中配置对应的显示驱动。输入磁盘密码后继续启动至 SDDM，再输入用户登录密码；磁盘解锁和桌面登录使用各自的凭据。Esc 可切换启动详情，图形提示不可用时使用文本提示排障。Plymouth 配置进入 initrd，需要安装启动代次并重启才能验收。

## 桌面密码钱包

Chrome、VS Code 和 Bitwarden Desktop 通过标准 Secret Service 使用 KSecretD。KWallet Manager 可查看和管理条目。默认钱包为 `kdewallet`。钱包密码与系统登录密码一致时，SDDM 通过 PAM 传递解锁凭据，Sway 在显示环境就绪后完成自动解锁。自动登录时需手动解锁钱包。

钱包保存在 `~/.local/share/kwalletd/`，偏好保存在可写的 `~/.config/kwalletrc`，两者持久化并纳入 Restic。恢复钱包后使用其原密码解锁；修改系统登录密码后，可在 KWallet Manager 中同步修改钱包密码。

```sh
busctl --user status org.freedesktop.secrets
wallet_path=$(busctl --user call org.freedesktop.secrets /org/freedesktop/secrets \
  org.freedesktop.Secret.Service ReadAlias s default | cut -d '"' -f 2)
busctl --user get-property org.freedesktop.secrets "$wallet_path" \
  org.freedesktop.Secret.Collection Locked
```

`Locked` 为 `false` 表示默认钱包已经解锁。`ReadAlias` 返回 `/` 时尚未设定默认钱包，可在 KWallet Manager 中创建或选择 `kdewallet`。PAM 初始化服务完成后会退出；判断解锁状态使用 Secret Service 的 collection 属性或实际应用读取。KWallet Manager 的 Open 操作会打开管理视图；[兼容接口的 `isOpen`](https://github.com/KDE/kwallet/blob/v6.31.0/src/runtime/kwalletd/kwalletd.cpp) 查询该接口已登记的访问句柄。

## 随机壁纸

Sway 从 `~/Pictures/wallpaper` 中的 JPEG、PNG、WebP、BMP 图片随机选择壁纸，包括用户自己的图片。显示环境就绪后立即恢复上次壁纸，没有可用记录时从本地图库选择。会话内每 30 分钟换一张，有多张图片时避开上一张。所有显示器使用同一张图片，按 fill 裁切填满。

当前图片保存在 `~/.local/state/site-wallpaper/current`，最近下载尝试、成功时间和结果保存在同目录的 `fetch.json`；这些状态与图库均跨注销、重启保留。下载检查按上次尝试后一小时到期，成功、没有新图和失败都计入间隔。登录恢复剩余等待时间；已经到期或从未下载时补一次检查，登录本身不重置间隔。

下载获取 Bing 最近八张图片，使用 HTTPS、日期文件名、图片解码校验和原子发布。下载完成且获得新的有效图片后才切换背景；下载期间、失败或没有新图时保留当前画面。本地轮换独立运行，不等待网络。图库不自动删除旧图片。

Sway 使用原生背景命令设置桌面壁纸。配置重载和显示布局变化继续应用当前图片；定时任务随 Sway 会话启动和停止。可手动轮换、查看下一次下载时间和持久记录：

```sh
systemctl --user start site-wallpaper.service
systemctl --user list-timers --all 'site-wallpaper-fetch@*.timer'
cat ~/.local/state/site-wallpaper/current
jq . ~/.local/state/site-wallpaper/fetch.json
journalctl --user -u site-wallpaper -u site-wallpaper-apply \
  -u site-wallpaper-fetch -u site-wallpaper-schedule -b
```

## 常用操作

Sway 的快捷键：

| 快捷键 | 操作 |
| --- | --- |
| Super+Enter | Kitty |
| Super+D / Super+Shift+D | Rofi 应用列表 / 命令列表 |
| Super+H/J/K/L 或方向键 | 移动焦点；加 Shift 移动窗口 |
| Super+S / W / E | 堆叠 / 标签 / 切分布局 |
| Super+B / V | 横向 / 纵向切分 |
| Super+A | 焦点移到父容器 |
| Super+R | 调整大小模式；Enter / Escape 返回 |
| Super+减号 / Super+Shift+减号 | 显示 / 移入 scratchpad |
| Super+1…9 | 切换工作区；加 Shift 移动窗口到工作区 |
| Super+semicolon | 锁屏 |
| Super+P | 使用 wdisplays 调整显示器 |
| Super+Ctrl+左/右 | 将工作区移到相邻屏幕；加 Shift 仅移动窗口 |
| Print / Shift+Print | 区域 / 全屏截图到剪贴板 |
| Super+Print / Super+Shift+Print | 区域 / 全屏截图保存到 Pictures |
| Super+Shift+S | 区域截图后使用 Satty 编辑 |
| Super+Shift+P | 电源菜单：注销、重启、关机；检查重要进程后确认 |
| Super+Shift+E | Sway 原生退出确认 |
| Super+Space 或单按左 Shift | 切换英文与全拼 |

`rofi -show calc` 可计算，使用 Rofi 的接受自定义操作键复制结果；`rofi -show emoji` 选择后复制。截图按 `image/png` 写入 Wayland 系统剪贴板。`desktop-shot` 也可在命令行使用。

Sway 默认使用标签布局、纵向切分方向和居中标题，窗口间距为零。mpv、feh 和 Emulator 窗口默认浮动。

每个显示器上的 Waybar 都会高亮本屏当前可见的工作区。点击工作区按钮或按 Super+1…9 切换工作区，在按钮上滚动不会切换。建议使用纯数字编号。数字和自定义名称混用时，按钮可能按文本顺序排列。名称中的 `&`、`<`、`>` 等字符可能导致标签显示异常。

中间显示本屏活动窗口的标题，每个标题最多显示约 35 个半角字符的宽度，悬浮可查看完整标题。未聚焦的屏幕可能留空。按 Super+A 聚焦父容器时，栏中可能同时显示多个窗口标题。

右侧显示 CPU、内存、根 tmpfs 和持久磁盘用量、系统/用户失败单元数、网络、Tailscale、音量、电量与充电状态。四个时钟分别显示本地时间（`clock#local`）、协调世界时（`UTC`）、美西时间（`America/Los_Angeles`、`LA`）与中国时间（`Asia/Shanghai`、`CN`）。

Waybar 标题右侧的眼睛按钮可在演示时阻止空闲锁屏，初始关闭；再次点击恢复空闲锁屏。手动锁屏仍然可用。

启用完整桌面应用时，登录 Sway 会在 Firejail 中自动启动 KDE Connect 托盘指示器和后台服务。首次配对时，按 Super+D，在 Rofi 的应用列表中选择「KDE Connect」。有已配对的设备在线时，Waybar 显示图标，可通过托盘菜单操作设备。尚未配对或已配对的设备全部离线时，图标隐藏，指示器继续运行。

注销时，Sway 可能先于 KDE Connect 退出。即使指示器和后台进程都已退出、托盘注册也已清除，systemd 仍可能将相应的用户服务标记为失败。

Waybar 的有线和 Wi-Fi 分别显示，悬浮信息包含接口名、IP、网关和即时流量；Wi-Fi 另显示 SSID 与信号。Tailscale 悬浮显示本机连接状态及 Tailnet 地址。本地时钟悬浮显示日期和月历，UTC、美西与中国时钟悬浮分别显示对应时区的星期、日期与时间。电池显示充放电状态、剩余时间和功率；内存、磁盘、音频、亮度及温度也提供对应详情。

`Failed 0/0` 表示上次采样时系统和用户均无失败单元：`desktop-health.timer` 在登录满 30 秒及每次执行结束后每隔一分钟采样并原子写入 `${XDG_RUNTIME_DIR}/desktop-health.json`，Waybar 每 10 秒读取该快照（首次采样完成前显示 `?`），悬浮可查看系统和用户的失败单元名称；出现新失败单元时按作用域发送或就地更新包含具体单元名称的紧急通知，全部恢复后自动关闭对应通知。电量降至 60% 和 50% 时分别提醒，恢复充电后重新计次。温度、亮度及电池的时间和功率由设备支持情况决定。

Sway 登录时自动启动 Fcitx5。默认使用美式键盘和全拼，每个输入上下文初始为英文，独立保存中英文状态。拼音候选数跟随插件默认值（当前每页 7 个），候选窗默认使用 Catppuccin Mocha Mauve。可在 Fcitx 配置工具中更改主题等偏好，个人设置优先于系统默认值。显示器、Wi-Fi 和输入法偏好的保存位置见[本机配置](local-state.md)。

`firefox` 和桌面入口读取 `~/.config/mozilla/firefox/default`。默认资料使用 Arkenfox 加项目覆盖项，保留会话、cookie 和登录资料，并安装 Violentmonkey。`firefox-origin` 使用独立的空白 `origin` 资料，显式传入 `--profile` 或 `-P` 可选择其他资料。

启用 `site.network.enable` 时，默认 Firefox、`firefox-origin` 和 Chrome 使用系统透明分流与 DNS。`firefox-direct` 使用 `~/.config/mozilla/firefox/direct` 与基础隐私偏好，`google-chrome-direct` 使用独立的 `~/.config/google-chrome-direct` 和 `~/.cache/google-chrome-direct`。这两个入口在各自的 Firejail 沙箱中经 `network-exclude` 访问物理网络与排除环境 DNS。见[网络指南](network.md#临时排除应用与-shell)。

VS Code 支持声明式扩展和界面安装，扩展数据与编辑器运行状态持久化。

Sway 下的 VS Code 和 Bitwarden Desktop 通过共享包装器 [nix/sway-xwayland.nix](../nix/sway-xwayland.nix) 以 XWayland 模式运行（`unset NIXOS_OZONE_WL` 并注入 `--ozone-platform=x11`），同时显式设置 `GTK_IM_MODULE=fcitx` 并将 `GTK_IM_MODULE_FILE` 指向由 `fcitx5-gtk` 构建生成的 Nix store `immodules.cache`。由于 Sway 会话默认清空 `GTK_IM_MODULE` 以供原生 Wayland 应用使用 `zwp_text_input_v3`，切换至 XWayland 的 Electron 进程必须附带上述 GTK3 模块配置才能在普通环境与 Firejail 沙箱内正常加载 Fcitx5 中文输入（覆盖 VS Code 编辑器、集成终端、Dev Container 及 Bitwarden 搜索框）。

该 XWayland 分支用于规避 Chromium `< 158.0.8106.0` 在 Sway + Fcitx5 下的原生 Wayland 启动竞态：窗口首次获得焦点时，Fcitx5 发送的输入法激活事件可能早于 Sway 下发的首份 XKB keymap 到达，触发 `xkb_state_update_mask()` 空指针崩溃（[Chromium commit `564344ab9eb8`](https://github.com/chromium/chromium/commit/564344ab9eb89b305366e60b4b4f8ab2f70e791c)，自 `158.0.8106.0` 起包含修复；当前锁定的 Electron 43 内置 `Chrome/150.0.7871.250`）。待两个应用的内置 Chromium 升级至 `158.0.8106.0` 及以上后可切回原生 Wayland。

## 音频与触控板

PipeWire 负责播放和录音，WirePlumber 管理设备与路由，提供 PulseAudio 与 64 位 ALSA 接口。浏览器会议、媒体、桌面录屏和虚拟机音频共用这套服务。点击 Waybar 音量图标打开 pavucontrol，可选择扬声器、耳机和麦克风。JACK 与 32 位 ALSA 按当前应用需求关闭。

PipeWire 的 X11 bell 模块关闭，音频服务不连接 Xwayland 的响铃通道。普通播放、录音和桌面通知音继续使用 PipeWire。检查会话切换期间的崩溃时，查看整个 boot 的 journal；重新登录后用户管理器可能重建，当前服务的 `NRestarts=0` 不能代表前一会话没有重启。

Sway 的触控板支持轻触点击、机械点击和常规方向的双指滚动。打字时暂时抑制触控板。

## 字体与缩放

| 用途 | 默认字体及回退 |
| --- | --- |
| 界面、无衬线正文 | Noto Sans → Noto Sans CJK SC |
| 衬线正文 | Noto Serif → Noto Serif CJK SC |
| Kitty | JetBrainsMono Nerd Font，12 pt；中文按覆盖范围回退 |
| 通用等宽正文 | Sarasa Term SC |
| Rofi | Noto Sans → Noto Sans CJK SC，16 pt |
| Sway 窗口标题 | JetBrainsMono Nerd Font → Noto Sans CJK SC，10 pt |
| Waybar | Noto Sans → Noto Sans CJK SC → Symbols Nerd Font，13 px |
| Emoji | Noto Color Emoji |
| Nerd 图标 | Symbols Nerd Font；等宽场景使用 Mono 版本 |
| 生僻字 | Jigmo / Jigmo2 / Jigmo3 → Unifont |

简体中文字形在英文界面下同样优先。正文优先使用文字字体，emoji、图标和生僻字按覆盖范围回退。GTK、KDE 应用和通知使用系统字体默认值。KDE 应用从可写的 `~/.config/kdeglobals` 读取个人覆盖。窗口标题与状态栏使用上表的尺寸。Kitty 使用 JetBrains Mono 的等宽字形和编程连字，连字保持终端字符网格。浏览器通过 Fontconfig 使用通用字体。已有个人设置继续优先。

VS Code 编辑器和集成终端共用用户级字体设置，中文回退到 Sarasa Term SC。临时比较字体或字号时，在命令面板打开 `Preferences: Open Workspace Settings (JSON)`；确认后修改 [用户设置](../data/vscode.json)，并移除临时的工作区覆盖，让其他项目也使用这一偏好。项目自身的工作区设置优先于用户设置。

Emoji 遵循 Unicode 的文字与 emoji 表示：`☺`、`❤` 等文字形式可以是黑白，带 FE0F 的 `☺️`、`❤️` 以及默认 emoji 使用 Noto Color Emoji。字符位于 BMP 还是补充平面、UTF-8 编码占三个还是四个字节，都不能单独决定其显示样式；肤色、ZWJ、国旗和键帽还包含多个码点。Kitty 保留自动字体回退，不把整段符号范围强制映射到 emoji 字体。

[Sarasa Gothic](https://github.com/be5invis/Sarasa-Gothic) 的 Term SC 在同一字体内提供适合简体中文代码混排的中西文度量。

临时比较字号，不修改配置：

```sh
kitty -o font_size=14
rofi -show drun -font 'Noto Sans 18'
```

Kitty 中 Ctrl+Shift+加号 / 减号可放大 / 缩小，Ctrl+Shift+Backspace 恢复配置字号。确定偏好后修改 [桌面配置](../home/desktop.nix)。使用 wdisplays 调整显示缩放，在所用屏幕上确认实际大小与清晰度。字体自动检查的范围见[验证指南](validation.md)。

## 会话排障

```sh
echo "$XDG_CURRENT_DESKTOP $XDG_SESSION_TYPE"
login_user=$(id -un)
systemctl status "home-manager-${login_user}.service"
journalctl -b -u "home-manager-${login_user}.service"
systemctl --user status site-sway.target
```

激活报告用户文件冲突时，按[主机维护](maintenance.md#回退与激活故障处理)中的步骤保留和合并原文件。输入法、portal 和音频问题可查看用户 journal。`site-sway.target` 管理 Sway 专属服务，注销时随图形会话停止。

首次设备验收包括正常注销、屏幕锁、portal 共享和外接显示器。桌面检查与应用 VM 的范围见[验证指南](validation.md)。

## Shell 与日常工具

Safe Eyes 在图形环境和系统托盘就绪后启动。

`BROWSER=firefox` 和 `TERMINAL=kitty` 为支持这些变量的 CLI 提供选择；桌面文件关联由 MIME 设置管理。Bash 记录命令耗时和退出状态，将 sudo 缓存、Git 本地备份、Bitwarden 会话与直连 cgroup 的状态传给 Starship。直连 shell 显示 `[DIRECT]`。

Kitty 中 Ctrl+Shift+N / Ctrl+Shift+T 从当前目录打开新窗口 / 标签。

`git backup <名称>` 在 `~/backups/git/<名称>` 建立 bare 仓库，并把它加入 origin 的推送地址，另提供 `laptop-git-backup` 推送 remote。后续 `git push origin` 会更新本地备份；没有 origin 时可用 `git backup -f <名称>`，再推送到 `laptop-git-backup`。注册命令本身不立即复制所有分支。Starship 在这个本地备份目录不存在时提示。

Shell 便利入口与独立 Git 子命令见 [home/cli.nix](../home/cli.nix) 与 [home/cli-packages.nix](../home/cli-packages.nix)，开发容器、临时端口转发与隔离应用包装器集中在 [home/containers.nix](../home/containers.nix)。其中 `sing-box-log` 查看 `network` 命名空间的 journal，`sing-box-config` 查看已生成的运行配置。

先用 `bw login` 登录账户，再调用 `bw-unlock` 解锁并将会话 token 留在当前 shell 的 `BW_SESSION`；`bw-lock` 清理变量并锁定 CLI。提示符显示 `BW_SESSION` 是否存在，实际请求仍以 Bitwarden 的状态和响应为准，token 不写入历史或提示内容。

`nix-locate bin/rg` 可在离线索引中查询提供该文件的包。

`devc` 以当前目录名加随机后缀作为容器名和主机名启动交互式 `ghcr.io/hellodword/devcontainers-dev:latest` `bash` 会话（透传附加 `docker run` 选项，Bash 补全复用 `docker run` 的选项与参数值补全并合并 `--add-dir`、`--android`、`--ios`、`--dry-run`，不补全镜像与位置参数）。`devc` 根据宿主 NixOS 配置显式注入网桥可达的 `DEVCONTAINER_LOCAL_CACHE_ADDR`（`oranc`）与 `DEVCONTAINER_HOST_STORE_CACHE_ADDR`（`harmonia`），对选定本地镜像执行单次 `docker image inspect` 固定精确 `.Id` 并经 [cache_layout.py](../scripts/containers/cache_layout.py) 解析 `devcontainers.nix.cache-layout` Label 挂载 `~/.local/state/devcontainers/cache/<id>`，以 `--pull=never` 运行该 `.Id`。`~/.codex`、`~/.gemini`、`~/.paseo` 及 `opencode` 的配置/数据/状态目录映射至默认路径。

重复传入 `--add-dir <名称|路径>[:ro]` 可将 `~/dev/workspace/<名称>` 或指定宿主目录挂载至容器 `/workspaces/<目录名>`。附加目录默认可读写，带 `:ro` 后缀时整仓只读。主工作区和可写附加目录中已有的 `.devcontainer` 均以 `:ro` 挂载。补全器提示 `~/dev/workspace/` 下未挂载的同级仓库名与本地目录，进入容器后可按需向 `agy` / `codex` 显式传入 `--add-dir`。

`~/dev/workspace/agents-misc` 必须包含 `AGENTS.md` 和 `.agents`。主工作区和每个 `--add-dir` 附加目录采用相同的规则检查。`agents-misc` 自身直接使用仓库内的规则，读写权限随仓库的挂载模式而定。对其他工作区，`devc` 逐项检查规则路径，只接受缺失的路径或类型匹配的空占位项（`AGENTS.md` 为空普通文件，`.agents` 为空目录），遇到冲突即报错退出。可写工作区以 `:ro` 挂载两项共享规则。只读附加目录仅在已有对应空占位项时挂载该项规则。

传入 `--android` 时启用 USB 调试设备直通（`--device-cgroup-rule='c 189:* rmw'` 与 `/dev/bus/usb`）并只读挂载 `~/.android/adbkey(.pub)`（首次缺失且宿主装有 `adb` 时自动初始化密钥对）。`devc --dry-run` 输出完整 `docker run` 命令而不启动容器。

`devc --ios` 将宿主的 `/run/usbmuxd` socket 挂入容器。笔记本默认运行 `usbmuxd`，iPhone 信任这台电脑后，配对记录持久保存在宿主的 `/var/lib/lockdown`。`devc --ios --android` 可同时连接两类设备，在容器内分别用 `idevice_id -l` 和 `adb devices` 查看。开启 iPhone USB 个人热点时，可用宿主的 `sudo network-policy status` 查看当前物理出口。

`docker-port-forward` 提供前台临时端口转发（重复传入 `--forward <容器> <宿主端点> <容器端点>`，端点支持 `<端口>` 或 `<IPv4>:<端口>`，宿主缺省 `0.0.0.0:<端口>`、容器缺省 `127.0.0.1:<端口>`，提供运行中容器名补全）：目标容器含 `socat` 时直接经 `docker exec -i` 转发，无 `socat` 时按目标容器懒启动并复用单个与父进程 `stdin` 生命周期绑定的 `docker run --rm -i` `alpine/socat` 辅助容器，按 `Ctrl+C` 退出即自动回收。

`qrencode` 与 `qrencode-png` 在无网络的 Bubblewrap 沙箱中通过标准输入输出转换数据。`apkid`、`honor-downloader`、`gopeed`、`charles` 在 Docker + `runsc`（gVisor）容器中运行，需要宿主网络或内核隧道接口管理的 `mitm`（`--network=host`）与 `wg-serve`（`--cap-add=NET_ADMIN`）封装在常规 Docker 容器中，均仅按需挂载当前任务所需的最小输入输出路径。`httpserver [目录或文件]` 提供临时 HTTPS 分享，按 Ctrl+C 停止。长期共享与证书配置见[文件服务](files.md)。

## 应用隔离

下列应用的常规启动入口经过 Firejail，访问范围由 [home/sandbox.nix](../home/sandbox.nix) 中的 profile 配置：

| 应用 | 可用的个人文件范围 |
| --- | --- |
| Firefox | 自身配置、缓存和下载目录；浏览器保持自身沙箱 |
| Chrome | 可打开工作目录中的 PDF，并通过文件选择器上传文档和图片；浏览器保持自身沙箱 |
| Bitwarden Desktop | 客户端配置；通过受限 D-Bus 访问桌面密钥环、输入法和文件选择器 |
| Bitwarden CLI | CLI 配置和下载目录，导出文件可写到下载目录 |
| mpv | 可播放工作目录、共享目录和个人媒体目录中的文件；截图保存到图片目录 |
| feh | 可查看工作目录、共享目录及个人图片，也可打开 `~/.codex/generated_images` 与 `~/.gemini/{antigravity-cli,antigravity}/brain` 会话目录中的图片文件 |
| SQLite Browser | 应用配置和文档目录 |
| KDE Connect | 自身配置、下载目录和 `~/share`，允许局域网配对与传输 |
| LibreOffice | 自身配置、文档、下载、图片、桌面与 `~/share` 可写，`~/dev` 只读。`~/dev/workspace/` 下各仓库根目录的 `.secrets/` 和 `keys.txt` 禁止读取。应用离线运行 |
| Anytype | 自身配置与文档、下载目录 |
| Remmina | 自身配置、只读 `~/.ssh` 与下载目录；SSH 公私钥用于远程连接认证 |

Chrome、feh、mpv 和 LibreOffice 都能读取 `~/dev`，在沙箱内该目录为只读；需要保存修改时，可另存到 `~/share` 或下载目录。feh 对 `~/.codex/generated_images` 及 Antigravity 会话图片文件同样只读。`~/share` 可用于临时交接其他位置的文件。命令行接受白名单内的相对路径和绝对路径，含空格的路径用引号包裹；桌面入口使用同一访问范围。

`/run/current-system` 保留为 NixOS 共享资源入口，供 GTK 读取输入法模块缓存、主题和其他声明式资源。持久化目录通过正常的 home 路径使用，直接访问 `persistRoot` 受到限制。图形应用按需获得输入法、通知、文件选择器及密钥环的 D-Bus 通信权限。VS Code Dev Containers 和 Kitty 使用常规启动方式，保留开发环境访问能力。

这些入口用于限制应用对会话资源的访问；用户仍可显式启动 Nix store 中的原始程序。文件选择器可选择的实际范围由 profile 的文件系统视图决定。需要扩展某个应用的访问目录时，调整对应 profile，按实际用途开放路径。

Safe Eyes、显示器适配等后台服务使用 systemd 的文件系统与权限限制；对应服务只看到各自配置目录。组件选择及服务边界见[权限边界](architecture.md#权限边界)。
