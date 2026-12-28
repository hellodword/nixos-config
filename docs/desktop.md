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

Sway 的 Super+Shift+P 打开电源菜单，也可运行 `desktop-power`。菜单提供 Log out、Reboot、Power off。执行前列出仍在运行的 Firefox、Chrome/Chromium、VS Code、Bitwarden、`devc` 开发容器和 VirtualBox/QEMU 虚拟机，以应用名、进程或容器数及标识展示；重启与关机还检查其他用户的虚拟机，以及正在执行或排队的备份、检查、恢复演练和仓库维护任务。笔记本主机通过 `AllowSuspend = false` 与 `AllowHibernation = false` 关闭挂起与休眠，合盖不触发任何电源动作。

有上述工作时，关闭提示框，正常退出应用或等待任务结束，再次打开菜单。菜单不会结束这些进程，也不提供强制继续。检查通过后显示确认，默认选择 Cancel；确认执行前再次检查。进程检查用于提醒仍在运行的工作，不能判断文档是否已保存。重启与关机也遵守 logind 的 inhibitor。

Log out、Super+Shift+E 原生退出确认以及会话生命周期监控服务（`sway-session-watch`、`site-session-watch@`）在触发 `swaymsg exit` 或回收图形 target 前，都会先清理 `systemd --user` 与 D-Bus 激活环境中的 `WAYLAND_DISPLAY`、`SWAYSOCK`、`DISPLAY`，防止注销期间迟到的服务激活连接到即将退出的合成器套接字。

注销会结束当前图形会话及其窗口，桌面专属服务、通知和 portal 随会话停止。系统服务和系统级备份任务不随图形注销停止。普通用户服务是否继续取决于其所属 target、其他登录会话和用户管理器生命周期；关闭桌面终端前，应将需要继续运行的任务放入适当的服务中。新桌面重新建立图形环境，应用的恢复能力由应用自身决定。

`desktop-health.service` 的停止期限为五秒。注销中断壁纸下载时，会话保留当前图片与下载尝试时间，下次登录恢复调度。

其他关机入口如何中断备份，以及遗留锁的处理，见[备份退出行为](backup.md#注销关机保护与陈旧锁恢复)。

## 锁屏与启动解锁

Sway 在空闲一分钟后锁屏，也可按 Super+semicolon 手动锁屏。两种方式均立即要求密码。锁屏使用本地的深蓝紫色几何渐变背景，按各屏幕布局裁切。

启动时由 Plymouth Breeze 显示 LUKS 解锁提示，主机需要在 initrd 中配置对应的显示驱动。输入磁盘密码后继续启动至 SDDM，再输入用户登录密码；磁盘解锁和桌面登录使用各自的凭据。Esc 可切换启动详情，图形提示不可用时使用文本提示排障。Plymouth 配置进入 initrd，需要安装启动代次并重启才能验收。

## 桌面密码钱包

Chrome、VS Code、Bitwarden Desktop、Anytype 和 Remmina 通过标准 Secret Service 使用 KSecretD。KWallet Manager 可查看和管理条目。默认钱包为 `kdewallet`。钱包密码与系统登录密码一致时，SDDM 通过 PAM 传递解锁凭据；Sway 在显示环境就绪后先启动 `site-sway.target`（含 `swayidle` 自动锁屏）与壁纸调度，再执行钱包 PAM 解锁并容忍超时或异常，使钱包故障不会阻塞屏幕锁或图形会话启动。自动登录时需手动解锁钱包。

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

Sway 默认使用标签布局、纵向切分方向和居中标题，窗口间距为零。mpv、imv 和 Emulator 窗口默认浮动。

每个显示器上的 Waybar 都会高亮本屏当前可见的工作区。点击工作区按钮或按 Super+1…9 切换工作区，在按钮上滚动不会切换。建议使用纯数字编号。数字和自定义名称混用时，按钮可能按文本顺序排列。名称中的 `&`、`<`、`>` 等字符可能导致标签显示异常。

中间显示本屏活动窗口的标题，每个标题最多显示约 35 个半角字符的宽度，悬浮可查看完整标题。未聚焦的屏幕可能留空。按 Super+A 聚焦父容器时，栏中可能同时显示多个窗口标题。

右侧显示 CPU、内存、根 tmpfs 和持久磁盘用量、系统/用户失败单元数、有线/Wi-Fi、网络保护门禁（`custom/net`，读取 `/run/site-network-policy/public-status.json` 展示 `Protect` / `Lock` / `Closed` 与异常提示）、Tailscale、音量、电量与充电状态。四个时钟分别显示本地时间（`clock#local`）、协调世界时（`UTC`）、美西时间（`America/Los_Angeles`、`LA`）与中国时间（`Asia/Shanghai`、`CN`）。

Waybar 标题右侧的眼睛按钮可在演示时阻止空闲锁屏，初始关闭；再次点击恢复空闲锁屏。手动锁屏仍然可用。

启用完整桌面应用时，登录 Sway 会通过 `systemd --user` 常驻服务（`kdeconnect.service` 与 `kdeconnect-indicator.service`，同时屏蔽 XDG autostart 副本）在无特权 Bubblewrap 沙箱中自动启动 `kdeconnectd` 与托盘指示器；命令行 `kdeconnect-cli` 使用无 Wayland 的轻量 D-Bus 沙箱与守护进程通信。首次配对时，按 Super+D，在 Rofi 的应用列表中选择「KDE Connect」。有已配对的设备在线时，Waybar 显示图标，可通过托盘菜单操作设备。尚未配对或已配对的设备全部离线时，图标隐藏，指示器继续运行。

注销时，Sway 可能先于 KDE Connect 退出。即使指示器和后台进程都已退出、托盘注册也已清除，systemd 仍可能将相应的用户服务标记为失败。

Waybar 的有线和 Wi-Fi 分别显示，悬浮信息包含接口名、IP、网关和即时流量；Wi-Fi 另显示 SSID 与信号。Tailscale 悬浮显示本机连接状态及 Tailnet 地址。本地时钟悬浮显示日期和月历，UTC、美西与中国时钟悬浮分别显示对应时区的星期、日期与时间。电池显示充放电状态、剩余时间和功率；内存、磁盘、音频、亮度及温度也提供对应详情。

`Failed 0/0` 表示上次采样时系统和用户均无失败单元：`desktop-health.timer` 在登录满 30 秒及每次执行结束后每隔一分钟采样并原子写入 `${XDG_RUNTIME_DIR}/desktop-health.json`，Waybar 每 10 秒读取该快照（首次采样完成前显示 `?`），悬浮可查看系统和用户的失败单元名称；出现新失败单元时按作用域发送或就地更新包含具体单元名称的紧急通知，全部恢复后自动关闭对应通知。电量降至 60% 和 50% 时分别提醒（仅在 `notify-send` 成功送达后才推进本地提醒状态，通知服务暂未就绪时保留待提醒标记于下一周期补发），恢复充电后重新计次。温度、亮度及电池的时间和功率由设备支持情况决定。

Sway 登录时自动启动 Fcitx5。默认使用美式键盘和全拼，每个输入上下文初始为英文，独立保存中英文状态。拼音候选数跟随插件默认值（当前每页 7 个），候选窗默认使用 Catppuccin Mocha Mauve。可在 Fcitx 配置工具中更改主题等偏好，个人设置优先于系统默认值。显示器、Wi-Fi 和输入法偏好的保存位置见[本机配置](local-state.md)。

`firefox` 和桌面入口读取 `~/.config/mozilla/firefox/default`。默认资料使用 Arkenfox 加项目覆盖项，保留会话、cookie 和登录资料，并安装 Violentmonkey。`firefox-origin` 使用独立的空白 `origin` 资料，显式传入 `--profile` 或 `-P` 可选择其他资料。

启用 `site.network.enable` 时，默认 Firefox、`firefox-origin` 和 Chrome 使用系统透明分流与 DNS。`firefox-direct` 与 `google-chrome-direct` 使用各自独立持久化的配置与缓存目录，经 `net direct` 访问物理网络与排除环境 DNS（`169.254.53.54`）。见[网络指南](network.md#直连排除环境net-direct)。

VS Code 支持声明式扩展和界面安装，扩展数据与编辑器运行状态持久化，并启用 `remote.containers.mountWaylandSocket = true` 向 Dev Containers 转发宿主 Wayland 套接字。

Sway 下的宿主 VS Code 通过包装器 [nix/sway-xwayland.nix](../nix/sway-xwayland.nix) 以宿主 XWayland 模式运行，而沙箱化的 Bitwarden Desktop 和 Anytype 在各自的 Bubblewrap 沙箱内通过私有 `xwayland-satellite`（在私有 `/tmp` tmpfs 下建立 `01777` `/tmp/.X11-unix` 并关闭 TCP/local 监听）运行；两者均取消 `NIXOS_OZONE_WL`、注入 `--ozone-platform=x11`，并显式设置 `GTK_IM_MODULE=fcitx` 以及指向 `fcitx5-gtk` 构建生成的 Nix store `immodules.cache` 的 `GTK_IM_MODULE_FILE`。由于 Sway 会话默认清空 `GTK_IM_MODULE` 以供原生 Wayland 应用使用 `zwp_text_input_v3`，切换至 X11 的 Electron 进程必须附带上述 GTK3 模块配置才能在宿主环境与独立 `xwayland-satellite` 沙箱内正常加载 Fcitx5 中文输入（覆盖 VS Code 编辑器、集成终端、Dev Container 及 Bitwarden、Anytype 输入框）。

该 XWayland 分支用于规避 Chromium `< 158.0.8106.0` 在 Sway + Fcitx5 下的原生 Wayland 启动竞态：窗口首次获得焦点时，Fcitx5 发送的输入法激活事件可能早于 Sway 下发的首份 XKB keymap 到达，触发 `xkb_state_update_mask()` 空指针崩溃（[Chromium commit `564344ab9eb8`](https://github.com/chromium/chromium/commit/564344ab9eb89b305366e60b4b4f8ab2f70e791c)，自 `158.0.8106.0` 起包含修复；当前锁定的 Electron 内置 Chromium 仍低于 `158.0.8106.0`）。待对应应用的内置 Chromium 升级至 `158.0.8106.0` 及以上后可切回原生 Wayland。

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

`BROWSER=firefox` 和 `TERMINAL=kitty` 为支持这些变量的 CLI 提供选择。桌面文件关联由 MIME 设置管理。

Kitty 中 Ctrl+Shift+N / Ctrl+Shift+T 从当前目录打开新窗口 / 标签。

### Bash 提示符

交互式 Bash 在第一行用青色显示完整逻辑路径，主目录显示为 `~`。进入 Git 工作树后，路径后跟 `on ` 和紫色分支名。新仓库尚无提交时也显示分支名，detached HEAD 时显示短提交号。第二行的 `❯` 供输入命令，上一条命令成功时为绿色，失败时为红色。设置 `NO_COLOR=1` 可关闭提示符颜色。

路径前的标记按表中顺序显示，除 `[DIRECT]` 外均为黄色。

| 标记 | 含义 |
| --- | --- |
| `[DIRECT]` | 当前 shell 位于[直连排除 cgroup](network.md#直连排除环境net-direct)，以粗体红色提醒 |
| `[BW]` | 当前 shell 的 `BW_SESSION` 非空，实际解锁状态以 Bitwarden 的响应为准 |
| `[NO BACKUP]` | 在 Git 工作树中，`laptop-git-backup` 缺少推送地址或对应的本地目录不存在。目录存在也无法确认提交已备份 |
| `↕ 2` | 嵌套 shell 的 `SHLVL`，从 2 开始显示 |

第一行末尾的蓝色 `✦` 表示有后台任务，多个任务时附带数量。命令失败时显示红色 `exit N`，管道沿用 Bash 的退出状态。命令耗时达到 2 秒时显示黄色 `took 3s`、`took 1m 5s` 等，按整秒计时。

### 常用命令

`git backup <名称>` 在 `~/backups/git/<名称>` 建立 bare 仓库，并把它加入 origin 的推送地址，另提供 `laptop-git-backup` 推送 remote。后续 `git push origin` 会更新本地备份。没有 origin 时可用 `git backup -f <名称>`，再推送到 `laptop-git-backup`。注册命令本身不立即复制所有分支。

提示符按 `git backup` 写入的本地绝对路径检查推送目录。手动设置相对路径或 `file://` URL 时，`[NO BACKUP]` 的判断可能不准确。

Shell 便利入口与独立 Git 子命令见 [home/cli.nix](../home/cli.nix) 与 [home/cli-packages.nix](../home/cli-packages.nix)，开发容器、临时端口转发与隔离应用包装器集中在 [home/containers.nix](../home/containers.nix)。其中 `net logs` 与 `sing-box-log` 查看网络服务日志，`sing-box-config` 查看已生成的运行配置。

先用 `bw login` 登录账户，再调用 `bw-unlock` 解锁并将 token 保存在当前交互式 shell 的非导出变量 `BW_SESSION`（`export -n BW_SESSION`）。这种设计既保留提示符中的 `[BW]` 标记，又使普通子进程无法从继承环境中读取该 token；`bw` shell 包装函数仅在调用 `bw` CLI 时单次透传 `BW_SESSION`，再由沙箱包装器通过一次性密封 `memfd` 注入并在 `exec` 前关闭描述符。`bw-lock` 锁定 CLI 并清理 `BW_SESSION`。

`nix-locate bin/rg` 可在离线索引中查询提供该文件的包。

笔记本默认运行 `usbmuxd`，iPhone 信任这台电脑后，配对记录持久保存在宿主的 `/var/lib/lockdown`。开启 iPhone USB 个人热点时，可用宿主的 `net` 查看当前物理出口。

`devc` 是个人日常使用的轻量开发容器启动包装器（特意不维护独立自动化测试套件）：校验并拒绝指向工作区外部或为符号链接的 `.devcontainer` / `.devcontainer.json`，将两处配置及 `agents-misc` 共享规则只读挂载（`:ro`）入容器，与 `devcontainer-cache-prune` 通过文件锁协调空闲回收，并按单用户工作站效率模型在容器间共享 `CARGO_HOME`、`GRADLE_USER_HOME`、`CCACHE_DIR`、本地 `trusted=1` Nix 二进制缓存及宿主编码 Agent 配置目录（`~/.codex`、`~/.gemini`、OpenCode 等），支持按需直通 Wayland、`--android` 与 `--ios` 调试能力。

`docker-port-forward` 提供前台临时端口转发（重复传入 `--forward <容器> <宿主端点> <容器端点>`，端点支持 `<端口>` 或 `<IPv4>:<端口>`，宿主缺省 `0.0.0.0:<端口>`、容器缺省 `127.0.0.1:<端口>`，提供运行中容器名补全）：目标容器含 `socat` 时直接经 `docker exec -i` 转发，无 `socat` 时按目标容器懒启动并复用单个发行版无关的 `alpine/socat` 辅助容器；按 `Ctrl+C` 退出时先取消活动转发任务再关闭监听套接字，并以 `docker rm -f` 兜底回收辅助容器。

`qrencode` 与 `qrencode-png` 在无网络的 Bubblewrap 沙箱中通过标准输入输出转换数据。`apkid` 在无网络 Docker + `runsc`（gVisor）容器中运行，需要宿主网络或内核隧道接口管理的 `mitm`（`--network=host`）与 `wg-serve`（`--cap-add=NET_ADMIN`）封装在常规 Docker 容器中，均仅按需挂载当前任务所需的最小输入输出路径。`httpserver [目录或文件]` 提供临时 HTTPS 分享，按 Ctrl+C 停止。长期共享与证书配置见[文件服务](files.md)。

## 应用隔离

桌面与配套 CLI 应用统一使用无特权 Bubblewrap 沙箱（[nix/bwrap.nix](../nix/bwrap.nix)、[scripts/devtools/sandbox.py](../scripts/devtools/sandbox.py) 与 [home/sandbox.nix](../home/sandbox.nix)）：由单一监管器 `bwrap-exec` 建立 `wp_security_context_v1` Wayland 隔离上下文并持有 `close_fd` 至沙箱退出、托管按应用最小授权的 `xdg-dbus-proxy` 生命周期，以及加载默认 `libseccomp` 系统调用与套接字族过滤（禁用 32 位兼容调用表、高危内核接口与非 UNIX/INET/NETLINK 套接字）；X11 Electron 应用运行沙箱私有的 `xwayland-satellite`，各应用的挂载范围按需声明：

| 应用 | 可用的个人文件与能力边界 |
| --- | --- |
| Firefox / `firefox-origin` / `firefox-direct` | 默认与 `origin` 共享 `~/.config/mozilla/firefox`、`~/.cache/mozilla/firefox` 与 `~/Downloads`；`firefox-direct` 使用独立持久化的 `~/.config/mozilla/firefox-direct` 与 `~/.cache/mozilla/firefox-direct`，两者互不可见；保留浏览器内部嵌套 userns 内容沙箱 |
| Chrome / `google-chrome-direct` | 默认读写 `~/.config/google-chrome`、`~/.cache/google-chrome`，`google-chrome-direct` 读写独立的 `~/.config/google-chrome-direct` 与 `~/.cache/google-chrome-direct`；另共享 `~/.pki`、`~/Downloads`、`~/Documents`、`~/Pictures`、`~/share` 可写与 `~/dev` 只读，保留内部嵌套 userns 沙箱 |
| Bitwarden Desktop | 私有 `xwayland-satellite`；读写 `~/.config/Bitwarden` 与 `~/Downloads`，通过受限 D-Bus 访问桌面密钥环、输入法、通知和 portal |
| Bitwarden CLI (`bw`) | 纯 CLI 沙箱（无 Wayland/D-Bus/GPU），读写 `~/.config/Bitwarden CLI` 与 `~/Downloads`，`BW_SESSION` 经密封 `memfd` 与 `bwrap --args` 注入 |
| mpv | 原生 Wayland；`~/dev` 与当前工作目录只读，`~/.config/mpv`、`~/.local/state/mpv`、个人媒体/文档/下载目录与 `~/share` 可写 |
| imv | 原生 Wayland 离线看图工具（默认关联 PNG/JPEG）；`~/dev`、`~/.config/imv` 与当前工作目录只读，`~/Pictures`、`~/Downloads`、`~/Documents` 与 `~/share` 可写；命令行显式传入 `~/.gemini` 或 `~/.codex/generated_images` 下的单个图片文件时，仅将该目标文件单文件只读挂载，同目录其余文件不可见 |
| SQLite Browser | 原生 Wayland 离线运行；`~/.config/sqlitebrowser`、`~/Documents`、`~/Downloads`、`~/share` 及安全工作目录可写（支持 SQLite `-wal`/`-shm` 旁路文件） |
| KDE Connect | `kdeconnectd` 开放局域网通信与 `~/.config/kdeconnect`、`~/.local/share/kdeconnect`、`~/Downloads`、`~/share`；`kdeconnect-indicator` 与图形辅助工具无直接网络，经 D-Bus 与守护进程通信；`kdeconnect-cli` 为无 Wayland 的轻量 D-Bus 沙箱 |
| LibreOffice | 原生 Wayland 离线运行；`~/.config/libreoffice`、`~/Documents`、`~/Downloads`、`~/Pictures`、`~/Desktop` 与 `~/share` 可写，`~/dev` 只读 |
| Anytype | 私有 `xwayland-satellite`；读写 `~/.config/anytype`、`~/Documents` 与 `~/Downloads` |
| Remmina | 原生 Wayland；读写 `~/.config/remmina`、`~/.local/share/remmina`、`~/.config/freerdp`、`~/Downloads` 与 `~/share`，只读挂载 `~/.ssh` 供远程连接认证 |

Chrome、imv、mpv 和 LibreOffice 都能读取 `~/dev`，在沙箱内该目录为只读（同时自动遮蔽仓库内的 `.secrets`、`keys.txt`、`*.key` 等敏感路径）；需要保存修改时，可另存到 `~/share` 或下载目录。`~/share` 可用于临时交接其他位置的文件。命令行接受已授权范围内的相对路径和绝对路径，含空格的路径用引号包裹；桌面 `.desktop` 与 D-Bus `.service` 入口重写指向同一沙箱包装器。

`/run/current-system`、`/etc/fonts`、`/etc/xdg` 与字体/图标/光标主题闭包只读挂载为共享桌面资源入口。持久化目录通过正常的 home 路径按应用显式挂载，`/persist` 及未授权的浏览器、钱包、SSH/GPG 与编码 Agent 目录一律隔离。图形应用仅获得其声明的输入法、通知、portal（限定 `/org/freedesktop/portal/desktop/{request,session}/*`）或密钥环 D-Bus 权限。宿主 VS Code 与 Kitty 使用常规启动方式，保留开发环境访问能力。

文件选择器可选择的实际范围由各应用 `scoped` 沙箱的文件系统视图与文档 portal 共同决定。需要扩展某个应用的访问目录时，在 [home/sandbox.nix](../home/sandbox.nix) 中调整对应包装器的 `roBinds` 或 `rwBinds`。

Safe Eyes、显示器适配等后台服务使用 systemd 的文件系统与权限限制；对应服务只看到各自配置目录。组件选择及服务边界见[权限边界](architecture.md#权限边界)。
