# 文件服务

长期共享目录是 `~/Downloads/shared`，普通账号的目录是其中的 `user`。浏览器、WebDAV 和 SMB 操作同一份文件。

| 入口 | 认证与范围 |
| --- | --- |
| `https://<地址>:8443/` | 设备证书验证通过后网页登录；`admin` 可读写全部目录，`user` 可读写 `/user/` |
| `smb://<地址>` | 登录后打开 `files`：`admin` 看到全部目录，`user` 看到自己的目录 |
| `https://<地址>:8444/` | `httpserver` 当前分享的内容，只读，可设置访问码 |

连接使用本机、局域网或 Tailscale 地址；SMB 要求 SMB3 加密。两个 HTTPS 端口使用同一张服务端证书，客户端证书策略分别设置在各自的 TLS 监听点：8443 要求设备身份，8444 不请求客户端证书。因此同一域名或 IP 可以同时用于两个入口。证书 SAN 包含域名和 IP，不包含端口。

在两个端口输入 `http://` 地址，GET 和 HEAD 请求都会跳转到相同主机、实际端口、路径与查询参数的 HTTPS 地址。上传、登录和访问码提交使用 HTTPS。

8443 的网页登录使用 Host-only、`SameSite=Lax` 安全 Cookie，浏览器保留登录状态，会话有效期九十天，支持通过书签打开或由 `http://` 跳转直达。服务重启和主机重启保留会话；修改密码并部署后需要重新登录。退出操作清除当前登录会话。同端口 WebDAV 使用设备证书与同一账号密码；SMB 使用账号密码。

## 配置服务端证书

laptop profile 启用 `site.files`，用主机用户名确定共享目录。部署前，用 SOPS 编辑主机的 `system.sops.yaml`，填写 `files.adminPassword`、`files.userPassword` 和 `files.certificateNames`；完整字段见[凭据示例](../data/secrets/system.example.yaml)。

`certificateNames` 使用 YAML `|` 多行字符串，每行填写一个实际访问的域名或 IP：

```yaml
files:
  certificateNames: |
    localhost
    127.0.0.1
    ::1
```

域名通配符直接按行填写（如 `*.example.test`），覆盖该域名下一级子域名。IP 需精确匹配；经常切换网络时可使用稳定的 Tailscale 域名。

`sops-nix` 按 `files/certificateNames` 单字段提取至 root 私有的 `/run/secrets/files-certificate-config`（不含其他系统凭据），签发命令自动区分域名和 IP。服务端证书私钥仅 root 可读。

构建并切换系统，重新登录以加载共享组成员身份，再签发服务端证书并为本机安装客户端证书：

```sh
sudo site-files-certificate
sudo site-files-client install
```

服务端 CA 保存在 `/var/lib/site-files/ca.crt`，有效期二十年；服务端证书有效期 825 天。地址变更时编辑 SOPS 字段并部署，再运行 `sudo site-files-certificate`；证书到期时直接重新签发。签发复用原 CA 并重启 HTTPS 服务。`site-files-client install` 默认按主机名签发或复用本机设备身份，并将服务端信任根与客户端身份同步至本机用户的 Chrome/Chromium NSS 库（`~/.pki/nssdb`）、Firefox 各 profile NSS 库及 `~/.config/site-files/`；若浏览器正处于打开状态，重启浏览器即可加载新证书。

## 为设备安装证书

每台设备使用独立身份。设备 CA 有效期二十年，设备证书有效期十年，包含 `clientAuth` 用途。设备 CA 与服务端 CA 分开保存，设备身份通过证书链验证及授权名单后才能使用 8443。

在 laptop 上签发并导出：

```sh
sudo site-files-client issue iphone
sudo site-files-client export iphone --output-dir ./iphone
httpserver --random-code ./iphone
```

`export` 创建仅调用用户可访问的新目录，一次生成三个文件：

| 文件 | 用途 |
| --- | --- |
| `iphone.mobileconfig` | iOS 描述文件，包含服务端 CA 和加密的设备身份 |
| `iphone.p12` | Android、Windows、Linux 的加密设备身份（OpenSSL 3 现代默认加密参数） |
| `server-ca.cer` | Android、Windows 的服务端信任根 |

命令交互询问 P12 密码，安装身份时输入同一密码。目录权限为 `0700`，文件权限为 `0600`。

终端会显示局域网地址、二维码、访问码，以及实际由 8444 提供的服务端证书和服务端 CA 的完整 SHA-256 指纹。

首次访问的顺序如下：

1. 用设备扫描二维码，打开 8444。尚未安装 CA 时浏览器会提示证书不受信任；临时允许这次证书错误并继续访问，再进入浏览器自身的连接安全详情，选择当前站点的**服务端证书**。
2. 将其完整 SHA-256 指纹与 laptop 终端中 `8444 server certificate` 的值逐项比较。核对的是浏览器实际收到的 TLS 证书；网页正文显示的指纹不能用来确认连接身份。
3. 指纹一致后，在网页输入访问码，从文件列表下载本平台需要的文件，按下面的平台说明安装。P12 密码在系统导入身份时输入。
4. 打开 `https://<地址>:8443/`，选择设备身份，再使用 `admin` 或 `user` 登录。
5. 在 laptop 按 Ctrl+C 结束分享，删除两端已用完的导出文件。

这次人工核对用于防止证书交付过程被中间人替换。比较叶证书时使用终端的 `8444 server certificate` 指纹；安装信任根时使用 `Server CA` 指纹。指纹不一致或浏览器无法显示完整指纹时，先停止输入访问码并核对连接地址。

### iOS 27 / Safari

使用 Safari 下载描述文件并访问 8443。描述文件安装的设备身份保存在 Apple 应用可访问的钥匙串组，Safari 可直接使用；第三方应用需要自行实现身份导入，见 [Apple 身份访问说明](https://developer.apple.com/library/archive/qa/qa1745/_index.html)。

Safari 网页下方菜单 → **Privacy & Security → Connection Security Details → Details**。在证书链中选站点叶证书，查看 SHA-256，按上面的顺序核对。

在文件列表点击 `iphone.mobileconfig`，允许 Safari 下载描述文件。到“设置 → 已下载描述文件”安装，输入设备解锁密码及 P12 密码。安装器会将描述文件标为“未签名”；这是描述文件本身的签名状态，文件来源通过前述 HTTPS 连接的指纹核对确认。

安装后，到“设置 → 通用 → 关于本机 → 证书信任设置”，开启对 `Private file sharing CA` 的完全信任。

网页分发、安装及手动根证书信任见 [Apple 分发说明](https://support.apple.com/en-in/guide/profile-manager/pmdbd71ebc9/mac)、[描述文件安装说明](https://support.apple.com/en-us/102400)和[证书信任说明](https://support.apple.com/en-us/102390)。

### Windows / Edge、Chrome

从地址栏的连接信息打开证书查看器，选择站点叶证书并查看 SHA-256；也可用开发者工具的 **Security → View certificate**，[Edge 操作说明](https://learn.microsoft.com/en-us/microsoft-edge/devtools/security/)。

下载 `server-ca.cer` 和 `iphone.p12`。将前者导入“当前用户 → 受信任的根证书颁发机构”，后者导入“当前用户 → 个人”，输入 P12 密码。

### Android 15 / Chrome

从地址栏连接信息进入证书详情，选择站点叶证书并核对 SHA-256。

下载 `server-ca.cer` 和 `iphone.p12`，分别安装：

1. 在系统设置中打开 **Security & privacy → More security & privacy → Encryption & credentials → Install a certificate → CA certificate**，选择 `server-ca.cer`。
2. 安装 `iphone.p12` 时，在 **Choose a certificate type** 中选择 **VPN & app user certificate**，输入导出时设置的 P12 密码。

安装完成后，在系统的 Chrome 应用信息中选择“强行停止”，再重新打开 Chrome，访问完整的 `https://<地址>:8443/`。选择设备证书后，连接详情应显示安全，再使用 `admin` 或 `user` 登录。

## 管理设备与状态

```sh
sudo site-files-client list
sudo site-files-client revoke iphone
```

`list` 显示设备名、授权状态、到期时间和 SHA-256。签发和撤销都会更新授权名单并重启 HTTPS 前端，关闭两个端口的已有连接，包括正在进行的临时下载。替换身份时用新名字签发，确认可用后撤销旧身份。

证书、私钥、设备授权、账号与会话状态保存在 `/var/lib/site-files`，随 laptop profile 持久保存并纳入备份。恢复时保留 CA、私钥和授权状态的配套文件，客户端可继续使用原有信任。共享目录沿用 Downloads 的持久化；需要备份的共享资料按[备份范围](backup.md)另行选择。

服务准备共享目录的属主、共享组与组继承权限，网页、WebDAV 和 SMB 创建的文件允许本机用户通过共享组读写。本机新建或移入的文件沿用其 Unix 权限；可用 `namei -l ~/Downloads/shared/user` 检查目录权限。

## 临时分享

```sh
httpserver
httpserver ./report.pdf
httpserver ~/Pictures/trip
httpserver --spa ./dist
httpserver --browse ./site
httpserver --random-code ./iphone
httpserver --code '自行指定的访问码' ./directory
```

`:8444` 临时分享在无网络只读 gVisor 容器（`runsc-files`）内采用 **Nginx 边界网关 + Dufs 文件/静态 Web 引擎**的分工选型：Dufs 原生支持 Unix socket 监听、响应式目录界面、静态站点与 SPA 渲染及运行时文件头嗅探；前置 Nginx 承担敏感路径正则硬 `404` 阻断、会话访问码登录网关、MIME 精细归一化、`gzip` 压缩与标准 CORS 控制。

- **静态 Web 与目录浏览双栖服务**：默认分享当前目录；目录包含 `index.html` 时直接作为标准静态 Web 站点提供服务，不含 `index.html` 时展示响应式文件管理界面（支持跨子目录递归搜索、将当前目录或任意子目录流式打包为 `.zip` 下载、按名称/时间/体积排序、`?hash` 查看 SHA-256 校验值及只读 WebDAV；命令行 `curl` 访问自动返回精简 HTML 列表）。`--spa` 将未命中的前端路由回退至 `/index.html` 以支持单页应用预览；`--browse` 在含 `index.html` 的目录中强制打开文件管理界面。传入单文件时，根地址 `https://<地址>:8444/` 与 `/<文件名>` 直接返回该文件。
- **智能 MIME 与传输策略**：结合扩展名映射、Dufs 运行时文件头字节嗅探与宿主机 `libmagic` 单文件魔数识别——现代前端资源（`.woff2`/`.ttf`/`.otf` 字体、`.mjs`/`.cjs` ES 模块、`.wasm`、`.webmanifest`）、图片、音视频、PDF 和 iOS `.mobileconfig` 按原生类型返回；Markdown、常见源码与配置文件（含 UTF-8 TypeScript `.ts`、Rust `.rs`、Nix `.nix` 等）及无后缀 UTF-8 文本文件（如 `README`、`LICENSE`、`Justfile`）均以 UTF-8 文本在浏览器内直接阅读；无后缀单文件优先按魔数返回已识别的二进制类型，其余未知二进制文件返回 `application/octet-stream`。文件响应支持 `HEAD`、`Range` 分片、`ETag` 协商缓存及文本/脚本/WASM 的 `gzip` 压缩；未设置访问码时刻意开启通配 `Access-Control-Allow-Origin: *` 与 `OPTIONS` 预检响应，便于个人局域网及跨端口前端调试直接加载资源。
- **安全边界与明确不纳入的威胁范围**：安全兜底由 HTTPS 传输与证书指纹人工核对、可选会话访问码（登录接口按 HAProxy `ipmask(32,64)` 归一化的客户端 IPv4 `/32` 或 IPv6 `/64` 前缀限流，且开启访问码时敏感路径规则同样先校验会话 Cookie、未登录统一返回登录页而不暴露路径存在性）、敏感路径与名称的 Nginx 硬 `404` 阻断及容器挂载命名空间内的空只读文件/目录遮蔽、彻底拒绝包含任何符号链接的分享源或子目录，以及无网络只读 gVisor 沙箱与受信号保护的命名容器清理共同承担，核心目标是防范**宿主机远程代码执行（RCE）、敏感文件越权泄漏（含 `/?zip` 归档与搜索）、未授权访问与链路中间人替换（MITM）**。常规浏览器侧内容沙箱限制（如在 `:8444` 分享页面上施加 `Content-Security-Policy: sandbox`、`X-Content-Type-Options: nosniff` 或阻断同源/跨源子资源读取）不在防护范围内，分享页面中的脚本、字体、样式、存储与跨源请求均按标准 Web 环境运行；`:8443` 长期文件服务在读取请求正文前即强制完成 mTLS 客户端证书与设备白名单校验，并通过独立端口源及 HAProxy 剥离非分享 Cookie 保持独立隔离。

命令为活动的局域网网卡地址分别打印 URL 和二维码，包括由实际网卡承载的 bridge 或 VLAN；找不到这样的地址时显示 localhost。每个地址都会检查证书 SAN，缺少的地址仍会显示，并提示添加到 SOPS 的 `files.certificateNames`。将常用地址逐行加入该字段、部署并重新签发即可。

`--random-code` 生成 12 位大写字母和数字，终端与网页输入框均以 `XXXX-XXXX-XXXX` 显示。输入框自动大写、分组，也可粘贴带或不带连字符的访问码。`--code` 使用自行指定的原值。

访问码只用于当前分享；浏览器通过验证后持有 Secure、HttpOnly、SameSite=Lax 会话 Cookie，且受控响应统一携带 `Cache-Control: no-store`。新分享生成新会话，二维码只包含地址。命令在前台显示请求概要，按 Ctrl+C 结束分享及正在传输的文件，一次只能运行一个分享；空闲入口返回 404。

传入路径按实际文件系统位置检查，包括持久目录的 bind mount 别名，且源路径及目录树内不得包含符号链接。整个 home 等宽泛根目录需要改为具体子目录；敏感名称与路径由 [`site.files.temporary`](../modules/services/files.nix) 声明，可在主机配置中追加。容器启动时对目录树内命中的敏感文件与目录额外挂载只读空掩码，前置 Nginx 对匹配的敏感路径返回 404（口令模式下未认证请求先返回登录页），Dufs 同时将其从目录列表、搜索和 `.zip` 归档中排除；普通点文件可通过具体 URL 访问。

临时容器以当前用户身份读取选定路径，只读挂载、拒绝任何符号链接，使用无网络的 gVisor 运行时。HTTPS 前端通过专用 Unix socket 转发请求，只向分享容器转交分享会话与归一化限流键，证书私钥留在 HTTPS 服务内。

## 访问与排查

本机终端在执行 `sudo site-files-client install` 后可直接使用 `~/.config/site-files/` 访问；其他 Linux 设备可使用自己导出目录中的 P12 验证证书并读写文件：

```sh
curl --cacert ~/.config/site-files/ca.crt --cert ~/.config/site-files/client.crt --key ~/.config/site-files/client.key \
  --user admin --upload-file ./report.pdf https://localhost:8443/user/report.pdf
curl --cacert /var/lib/site-files/ca.crt --cert-type P12 --cert ./linux/linux.p12 \
  --user user https://localhost:8443/user/report.pdf
smbclient //localhost/files -U user --client-protection=encrypt
```

两个 HTTPS 入口持续记录请求，在请求完成后向 journal 写入一条 JSON：

- 时间、入口端口、真实客户端 IP、method、含查询参数的 URL 和解码后的 path。
- 请求与响应的 headers，保留重复字段；内容采用 HAProxy 解析后的形式。
- 未压缩的 `text/*`、JSON、XML、表单等文本请求正文，按原始字节截取前 4096 字节，后续内容继续流式转发。
- 响应状态码、代理统计的收发字节数、总耗时、后端状态与耗时，以及连接结束状态；耗时单位为毫秒。

日志保留已通过端口级准入（`:8443` 仅记录通过设备证书校验的请求，`:8444` 记录临时分享请求）的 Authorization、Cookie、Set-Cookie、访问码请求头和文本正文原值，这是便于单机事后完整排障的有意设计，随仅 root/systemd-journal 可读的宿主 journal 按凭据资料保管。`httpserver` 终端显示临时分享后端的请求概要，完整记录在 HTTPS 前端的 journal 中。

```sh
sudo journalctl -u site-files-web.service --all -f -o cat
sudo journalctl -u site-files-browser.service -u site-files-dav.service -f -o cat
```

请求日志随系统 journal 持久保存和轮转；空闲临时入口的 404 也会记录。服务状态可从 `systemctl status 'site-files-*'` 查看。

`:8443` 由前置 HAProxy 按请求特征在同端口分流：网页界面由 FileBrowser Quantum 按账号目录范围隔离，WebDAV 与命令行 HTTP Basic/Digest 请求由 Dufs 按路径权限处理；Samba 按认证身份选择共享根目录。各后端与 HAProxy 前端均有独立的文件系统视图和私有网络空间，主机端口由 systemd 转发；PROXY protocol 保留客户端 IP 与入口端口。访问来源沿用[本地网络策略](network.md)。
