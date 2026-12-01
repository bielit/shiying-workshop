# 拾影工坊 · 双端架构与施工蓝图

阶段一交付，2026-12-01。下文路径均相对于项目根目录。供 Phase 2、Phase 3 实施和验收使用。

## 1. 交付边界和技术决定

用户在电脑双击「打开拾影工坊」，或在手机从 X 点「分享 → 拾影工坊」，就能预览视频、选画质与音轨，按一次「下载并保存」。两端都在本机完成解析、下载、转码和保存。手机关掉电脑仍能用全部本地功能。选择「交给电脑」才会向已配对的电脑发送任务。联网用途限于用户选择的网站和媒体、首次准备依赖及用户发起的版本更新。界面、队列、配对、二维码和格式转换均可在本地工作。

| 决定 | 取舍和落点 |
| --- | --- |
| Windows 用 Python 3.12 + PySide6 Qt Widgets 原生窗口 | Qt 直接接收资源管理器文件拖放、提供原生文件对话框和线程间信号。FastAPI + 网页壳还需处理 WebView2 或浏览器版本、窗口生命周期和本地文件桥接。接受 Qt 包较大的代价，固定一个原生入口。FastAPI/Uvicorn 只在用户开启局域网联动时提供接口。 |
| Android 用纯 Kotlin + Jetpack Compose Material 3 | 分享入口、前台服务、通知、相册、系统代理和原生进程管理本来就要写 Kotlin。采用 Flutter 还要维护 Dart 插件、平台通道和另一套构建约束。单 Gradle 应用直接使用 Android SDK 与 Maven AAR，两个端共享媒体规则。 |
| 媒体内核只维护一份 | 两端随包使用同版 yt-dlp、同一份 Python 媒体工作程序和预设契约。电脑调用项目内 FFmpeg；手机从同版 `youtubedl-android:library` 与 `:ffmpeg` 获取安卓 Python、FFmpeg 和 FFprobe。平台代码负责窗口、权限、队列和发布。 |
| 状态和文件归属明确 | 两端各用本地 SQLite 存任务，原始文件只读，下载临时件按任务隔离。成品验证后一次发布，重复提交、崩溃恢复和文件重名都有确定处理。 |

**工具链核查。** Windows 桌面端使用 64 位 Python 3.12（含 `pythonw`）。Android 构建使用 JDK 17、SDK Platform 36 和 Build Tools 36.1.0。核对 SDK 下的 `platforms/android-36/android.jar`、`build-tools/36.1.0/`、`cmdline-tools/latest/bin/apkanalyzer.bat`、`platform-tools/adb.exe` 和 `licenses/`。桌面端 FFmpeg、FFprobe 和 yt-dlp 由项目引导脚本准备，Android 构建通过项目内的 Gradle Wrapper 运行。

**输入边界。** 接受 HTTP(S) 网页、直链、明文媒体分片的 HLS 和受支持站点的普通 DASH 轨道；本地输入走文件选择或拖放。只处理公开或用户已获合法访问权限的非加密媒体。页面或清单报告 DRM、付费限制、验证码、机器人检查时终止并给出中文原因。Cookie 仅复用用户在网站正常登录、完成年龄确认后已有的访问权限。产品不含内置浏览器、嗅探、验证码服务、代办验证、令牌生成或代理轮换。测试只用自有、授权或可再分发的样本。施工与验收保留已有文件，命名冲突另取名；临时件的处置边界见第 3、5、7 节。

## 2. 工程布局和正常使用入口

以下是后续要建立的目录。阶段一实际交付仅为本文。

```text
video-harvester/
  docs/architecture-plan.md
  shared/
    contracts/{presets.v1.json,job.v1.schema.json,events.v1.schema.json,lan-v1.openapi.json,errors.zh-CN.json}
    engine/{worker.py,ipc.py,extract.py,transport.py,policy.py,download.py,probe.py,presets.py,progress.py}
    tests/{test_contracts.py,test_media.py,test_network.py,fixtures/}
  desktop/
    打开拾影工坊.vbs                 双击入口
    备用启动.cmd                     系统关闭 VBScript 时使用
    scripts/{bootstrap.ps1,lock-deps.ps1,verify-offline.ps1,verify-live.ps1}
    deps/{runtime-lock.json,requirements-win64.lock,wheelhouse/}
    app/{main.py,controller.py,scheduler.py,repository.py,worker_host.py,publish.py}
    app/ui/{window.py,preview.py,queue.py,settings.py,theme.qss,i18n/}
    app/platform_win/{proxy.py,secrets.py,single_instance.py,job_object.py}
    app/lan/{server.py,pairing.py,certs.py,discovery.py,library.py}
    tests/{test_queue.py,test_publish.py,test_lan.py}
    runtime/{active.json,slots/<代号>/{python/,.venv/,bin/}}
    data/{queue.sqlite3,settings.json,secrets/,work/<任务ID>/,covers/,logs/,downloads/,bootstrap-cache/}
  android/
    settings.gradle.kts, build.gradle.kts, gradle.properties, gradlew, gradlew.bat
    gradle/{libs.versions.toml,verification-metadata.xml,wrapper/{gradle-wrapper.jar,gradle-wrapper.properties}}
    app/{build.gradle.kts,gradle.lockfile,src/main/AndroidManifest.xml}
    app/src/main/java/cn/shiying/workshop/
      MainActivity.kt, ui/{Home,Preview,Queue,Library,Settings}.kt
      service/{MediaTaskService,TaskNotifications}.kt
      engine/{RuntimeInstaller,WorkerProcess,ProxyResolver}.kt
      data/{TaskDb,TaskRepository,MediaPublisher,SecretStore}.kt
      lan/{Discovery,PairingClient,AssetTransfer}.kt
    app/src/main/res/{values/strings.xml,xml/,drawable/}
    app/src/{test/,androidTest/}
    scripts/{build.ps1,verify-apk.ps1,verify-device.ps1}
    .local/{gradle-home/,android-home/,keys/,vendor/,evidence/}
```

构建时将 `shared/contracts` 与 `shared/engine` 从唯一源目录同步进 APK 的生成型 assets，另装入锁定的 yt-dlp wheel。桌面直接读同一源目录。契约字段为英文机器 ID，面向用户的设置、错误、空状态、通知及帮助一律用简体中文。两端校验契约版本与文件摘要，版本不兼容时提示「请更新拾影工坊」。

桌面首页提供「粘贴链接」「添加本地视频」与一个支持多文件的投放区。手机首页给出链接输入框和「解析」；分享进来直接显示已填链接，解析完成的主按钮为「下载并保存」。预览按视频列出缩略图、时长、编号，默认全选，画质默认「可用最高」，音轨默认「原始音轨」，封面默认「仅预览」。可展开逐条更改、另存所选封面。下载与本地转码共用预设选择器，折叠「高级参数」。队列显示实际阶段、大小、速度、剩余时间和操作；成品页提供「打开所在位置」或「查看相册」。首页只显示当前操作需要的控件。桌面按系统缩放，用微软雅黑及系统中文回退字体、焦点环和键盘粘贴；安卓用 Material 3 卡片、底部导航、系统字体缩放及至少 48dp 触控区。长标题换行，可访问性描述读出画质、音轨、进度和错误动作。

## 3. 任务模型、并发与恢复

**数据契约。** UTF-8 JSON，时间戳用 UTC RFC 3339，时长和片段位置用整数毫秒，文件大小用字节。主键为随机 UUID。批量输入最多每批 100 个源，超过时 UI 顺序分批。一次提交有 `batchId`，每个链接有父记录，每段视频或本地文件有自己的 `jobId`。父记录显示「完成 2/3」，一个子任务出错不会阻止其他项保存。

| SQLite 表 | 必须保存的字段与约束 |
| --- | --- |
| `batches, sources` | 批 ID、创建端、源类型、可展示的无敏感链接或本地引用、加密后的必要原始引用、解析摘要。远端请求另存设备 ID、幂等键、请求体摘要；唯一键为设备 ID + 幂等键。 |
| `jobs` | 父 ID、稳定媒体键、视频和音轨选择意图及已选格式 ID、预设 ID、参数 JSON、封面选择、状态、阶段、字节数、总量、尝试代数、下次重试时间、暂停原因、错误码、更新时间及版本号。`UNIQUE(source_id,media_key,variant_key)`。 |
| `checkpoints` | job、阶段、尝试代数、工作目录、源格式标识、已验证的 HTTP 验证器或分片序列、合并原料及哈希、发布意图。带签名的临时媒体地址仅在本次进程内有效。 |
| `assets` | assetId、jobId、种类、最终路径或 MediaStore URI、公开文件名、MIME、字节数、时长、SHA-256、发布状态。`UNIQUE(job_id,kind)`。缩略图缓存另外登记键和大小。 |
| `events, devices` | 单调递增事件序号、任务版本、脱敏增量；电脑端另存授权设备、令牌摘要、权限、到期和撤销时间。手机保存电脑的固定公钥指纹及加密令牌。 |

使用 SQLite WAL、外键、5 秒 busy timeout、单写入器。取队列时事务内按创建顺序和状态领取并增加代数，所有回报带 `jobId + attempt`；比较状态版本后写入。进程独占锁避免第二个调度器，重启对账后才领新任务。离散状态变化与事件同事务提交；进度 UI 最多 4 次/秒，数据库最多 1 次/秒并在阶段结束时强制写。数据库升级先做 SQLite 在线备份到新文件，按 `user_version` 单事务迁移。

```text
输入 → 解析 → 待选择 → 排队 → 下载 → 校验原料 → 转格式/重封装 → 发布 → 完成
本地文件 ───────────────────→ 探测 ──────────────┘
运行中 → 已暂停 / 等待重试 / 需要处理 / 失败 / 已取消
已暂停或可重试状态 → 新尝试 → 最近已验证的检查点
```

- 电脑最多同时解析 2、下载 2、转码 1，单下载最多 4 个分片。手机分别为 1、1、1，分片最多 2，重编码同时最多 1 个。等待编码的任务先释放下载槽。限流按站点共享。可重试网络错误最多自动重试 3 次，间隔 2、8、30 秒加少量抖动；429 优先遵照 `Retry-After`。权限、加密、验证码、空间及参数问题停止等待处理。
- **暂停**先写入意图，停止排新分片、落盘检查点，再收回进程。**取消**进入终态，保留已有原料和用户文件；用户点「重新下载」才创建新尝试。桌面工作进程及其子进程加入 Windows Job Object，退出前先请求正常停止再限时终止。手机由服务持有具体 Process，网络工作程序只做受控下载，FFmpeg 由服务单独托管。取消后须等句柄退出、丢弃过时代数回报，再释放槽。关桌面窗口有进行中任务时默认「暂停并退出」，同时提供「继续运行」。
- **HTTP 断点**使用稳定工作名和 `.part`。保存强 ETag，或 Last-Modified 加已知总长度。恢复先重新解析同一媒体与轨道，再发 `Range: bytes=N-`、`If-Range`；只对验证器一致且 `206 Content-Range` 正好从 N 起的响应追加。遇 200、416、源变更或无法证明一致，创建新尝试从头取该轨，旧文件不覆盖。已完整的另一个轨道按哈希复用。
- **HLS/DASH 分片**采用 VOD 媒体序号、分段时长、discontinuity、初始化段及内容身份组成检查点；原生下载器的 `.ytdl` 和 `.part` 随任务保存。签名过期重新解析，仅续接能证明同一轨道及同一时间线的完整分片。滚动直播无历史窗口时提示「直播已移动，可从现在继续」，不拼接缺口伪装成完整录像。没有总长度就显示已收字节或录制时长。
- **重启**把未完成的运行记录转为「已暂停・上次中断」，核对检查点、已发布成品和待发布意图。已发布且哈希相符则补记完成。编码中断从已下载的本地原料重转，不从半个 MP4 续编。电脑本地进度经 Qt queued signal 送主线程，Android 以数据库快照 + StateFlow 驱动界面，远端使用第 8 节的 SSE。

## 4. 网页解析、X、代理和登录态

### 4.1 两端共用的解析与下载过程

1. 从粘贴或分享文本提取 HTTP(S) URL，保留普通媒体直链的查询串。X 识别真实主机 `x.com`、`twitter.com` 及其 www/mobile 形式，依状态 ID 去重，规范成 `https://x.com/i/web/status/<id>`。指向 `/video/N` 的分享保留指定序号，先预选该条并提供「查看整条推文」。普通网页不随意改动查询参数；按站点返回的稳定媒体 ID 再去重。
2. 解析工作进程嵌入锁定的 `yt_dlp.YoutubeDL`，调用 `extract_info(url, download=False)`，取完整元数据。等价检查命令为 `python -m yt_dlp --ignore-config --skip-download --dump-single-json -- URL`。X 整帖解析允许展开 entries，逐条推文之外的大型站点播放列表先显示条目供用户选择，懒加载分页。限制单次解析、响应大小及递归深度。正常解析只取元数据、必要清单和所选预览图。
3. 单条结果视作长度为 1 的列表。对 `playlist/multi_video` 的 `entries` 递归展开，过滤图片和空条目，保留平台媒体 ID 与原序号；序号不能替代媒体 ID。X 的动图通常是无声循环视频，按视频下载，标注「动图・无声」，可直接改选 GIF。音轨选择列出语言、轨名、声道和码率；已内嵌音轨与视频流分开显示。重新解析时按媒体 ID 定位，绝不凭列表发生变化后的相同序号下载。
4. 默认在获准格式中按可见分辨率、帧率、源偏好和码率择优，按所选语言/原始音轨再选最佳音质。候选覆盖 `bestvideo*+bestaudio/best` 的分轨与合流两种情况，也接受真正无声的单视频流。用户指定的清晰度作为上限；指定的音轨或格式消失时显示「这个版本已变更，请重新选择」，不静默换语言。编码预设只在下载后起作用。预览显示源规格和预计输出规格。
5. 每条选定轨道独立写入私有工作区，保存 ID、原始轨道时基/起点、长度及哈希。选择合流格式时只取一次。普通 HTTP(S) 和无加密 HLS 单变体/音频组、DASH 分片走受控原生下载器；FFmpeg 只读本地已校验原料。直链先用请求头和有限文件头识别格式，允许服务器拒绝 HEAD 时用受限 GET。带 `ENDLIST` 的 HLS 按点播处理；无 `ENDLIST` 显示「录制直播」，确认录制时长后采集，默认 10 分钟，可在 1–120 分钟内设置或点「停止并保存」。
6. `transport.py` 作为锁定版本的网络适配层，覆写 `YoutubeDL.build_request_director`，只注册受控 HTTP(S) RequestHandler。每一次请求及重定向重新作代理、目的地址、Cookie 作用域和 HTTPS 证书判断，限制 10 跳。解析器、缩略图、清单、初始化段、分片及直链共用它。外部下载器、从环境自动加载的插件/配置及远程组件关闭；显式设 `js_runtimes={}`、`remote_components=[]`。保留站点正常公开提取路径；遇到反机器人门槛即报告。不得向 FFmpeg 转交未经检查的网络 URL。[yt-dlp 版本与选项](https://github.com/yt-dlp/yt-dlp/tree/2026.11.23) · [X 提取器与多视频结构](https://github.com/yt-dlp/yt-dlp/blob/2026.11.23/yt_dlp/extractor/twitter.py)
7. **非加密闸口**在元数据、清单和媒体头三个位置执行。排除 `has_drm`、加密格式和预付费/验证错误。HLS 解析主清单及实际选中的视频、音频子清单，每次直播刷新都检查 `EXT-X-KEY` 和 `EXT-X-SESSION-KEY`；`METHOD` 非 `NONE` 或无法判定时在请求密钥或相关分片前终止。DASH 检查选中 Representation 及其祖先的 `ContentProtection`，MP4/初始化段检查受保护的 sample entry 和加密标记（如 encv、enca、sinf、pssh）。只有通过检查的字节交给下载器及 FFmpeg。普通 HTTPS 传输可用。离线测试必须计数证明拒绝时密钥端点收到 0 个请求。
8. 封面候选取 `thumbnails` 的可用尺寸，以媒体 ID、候选 ID 和尺寸为缓存键，下载限 5 MiB、解码设像素上限，再生成 320px 列表图。缓存位于电脑 `data/covers` 或手机私有 cache；私密来源仅本地可读。用户选「另存封面」才发布独立 JPEG；选「从画面取封面」在本地解码第一张有效画面。封面失败时仍保留成功的视频，显示「封面未保存」并可单独重试。

工作进程通信使用 UTF-8 JSON Lines。宿主向 stdin 发 `start/routeResult/pause/cancel`，工作程序从 stdout 回 `ready/routeRequest/metadata/progress/checkpoint/error/done`，每条含 `jobId,attempt`，路由消息另含 `requestId`。两条管道独立读取，stderr 单独限量脱敏。Cookie 及代理凭据只在受控管道和内存中传递。手机桥接只需处理进程、系统代理和任务状态，不必重写提取器。

### 4.2 系统代理、手动代理与一键测速

| 场景 | 决策顺序与行为 |
| --- | --- |
| Windows「跟随系统」〔默认〕 | 读取当前用户 `HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings` 的 `ProxyEnable/ProxyServer/ProxyOverride/AutoConfigURL`，用 `WinHttpGetIEProxyConfigForCurrentUser` 取得自动检测状态。按目标 URL 解析有效 PAC/WPAD（WinHTTP 系统接口，有超时），采用其顺序及 DIRECT；无自动配置时使用静态分协议或单一代理，尊重通配符、`<local>` 等例外。无 Windows 配置时按目标 scheme 查 `HTTPS_PROXY/HTTP_PROXY` 再 `ALL_PROXY`，大小写兼容，尊重 `NO_PROXY`。所有来源均无配置才直连。PAC 失败或代理不可达，显示可修复错误，用户可改手动。只读系统设置。[Windows 自动代理](https://learn.microsoft.com/en-us/windows/win32/winhttp/winhttp-autoproxy-support) |
| Android「跟随系统」〔默认〕 | Kotlin 读取 `ConnectivityManager.getDefaultProxy()`，按 URL 调用 `ProxySelector.getDefault().select(uri)`，传回 DIRECT/HTTP/SOCKS 和例外结果供工作程序使用。无显式代理时走 Android 默认网络，应用进程及子进程同 UID，VPN 的包含/排除名单由系统决定。网络切换使旧路由缓存失效；PAC 没有可用结果时给出手动设置入口。[Android 默认代理](https://developer.android.com/reference/android/net/ConnectivityManager#getDefaultProxy()) |
| 手动覆盖 | 两端同一输入框，接受 `http://127.0.0.1:7890`、`socks5://127.0.0.1:1080` 或明确的主机端口，缺省 scheme 为 HTTP。校验主机、1–65535 端口、可选独立用户名和密码；拒绝路径、片段和未知协议。手动模式对外部媒体请求优先于系统和环境，SOCKS5 支持由代理解析域名。手机的 127.0.0.1 指手机自身。局域网配对/拉取直接访问用户选定的本地电脑，不经应用层公网代理，仍尊重系统 VPN 路由。 |
| 「测试连接」 | 用与真实任务相同的路由、TLS 信任和超时策略，先测代理握手，再对目标站点（默认 X 首页）做 3 次小型 HTTPS 请求，单次上限 5 秒，报告连通次数、中位耗时和站点 HTTP 状态。可选对已解析的公开样本 Range 读至多 1 MiB，报告实际字节/秒；无样本时只报延迟。403/429 显示「已连到网站，网站限制了请求」；主页可达不代表具体视频可下。 |

### 4.3 可选 Cookie

匿名为默认。设置中的「导入登录信息」使用 Netscape cookie.txt 格式，识别标准文件头、制表符七列、`#HttpOnly_` 前缀、域、子域标记、路径、Secure、到期值与会话 Cookie。限 5 MiB；显示可选站点和有效条数，不显示值。只导入用户选中且域名边界匹配的站点，发请求时服从 CookieJar 的域、路径、Secure、到期规则。X 可选 x.com 和 twitter.com，媒体 CDN 不继承主站 Cookie。跨域重定向重新生成 Cookie 头。

电脑按当前用户 DPAPI `CryptProtectData` 加密，`desktop/data/secrets` 用当前用户私有 ACL。安卓用 Android Keystore 的不可导出 AES-GCM 密钥，每次新随机 IV，密文放 `noBackupFilesDir`，关闭应用数据备份。解密到工作进程内存中的 CookieJar；不把完整 Cookie、代理密码、带签名 URL 写进日志、SQLite 明文、命令行、二维码或 LAN API。原导入文件保留在用户选的位置。桌面「从本机浏览器导入」默认关闭，每次明确选浏览器、配置文件、站点后才用 yt-dlp 的浏览器读取接口；在内存筛域，进程临时目录位于私有工作区。浏览器锁库、当前账户无权解密或受应用绑定加密保护时，提示从本人有权访问的浏览器提供标准文本文件。手机用系统文件选择器导入。忘记登录信息作用于本应用保存的凭据，界面注明范围。[yt-dlp Cookie 格式](https://github.com/yt-dlp/yt-dlp/wiki/FAQ) · [Windows DPAPI](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata) · [Android Keystore](https://developer.android.com/privacy-and-security/keystore)

## 5. FFmpeg 自动转格式引擎与预设规格

**共享契约。** 六个 ID 写进 `shared/contracts/presets.v1.json`，两端使用同一个 `shared/engine/presets.py` 生成参数数组。输入输出位置均为独立参数，不拼 shell 命令。下表的 `V` 代表 `-map 0:<视频流索引>`，`A` 代表 `-map <输入号>:<所选音频流索引>`；合流文件的输入号为 0，独立音频输入为 1。排除 attached_pic。没有音轨的视频省略 A 并用 `-an`；纯音频预设遇到无声源给出中文提示。

先运行 `ffprobe -v error -protocol_whitelist file,pipe -show_format -show_streams -of json INPUT`，记录容器、时长、编码、profile/level、像素格式、宽高、SAR、旋转、场序、色彩传递函数、实际帧率、声道和采样率。转码只接受已验证的本地媒体。公共前缀为 `ffmpeg -hide_banner -nostdin -n -v error -nostats -stats_period 0.5 -progress pipe:1`，每个 `-i` 前加 `-protocol_whitelist file,pipe`。所有命令都写入本次尝试的唯一临时名，并显式指定 muxer。默认仅保留所选音视频，去除字幕、数据轨与章节。来源为双轨时按原时间轴对齐，不使用会截断长轨的 `-shortest`。

| 预设 ID / 界面名称 | 输出参数与选择规则 |
| --- | --- |
| `mp4_hd` 通用高清 MP4 | 默认包络为横屏 1920×1080、竖屏 1080×1920、最高 30 fps。视频已是 H.264 Baseline/Main/High（含 Constrained Baseline）、8 位 yuv420p、逐行、SDR、方形像素、偶数尺寸、零旋转、level ≤4.1 且在包络内，可复制视频。音频为 AAC-LC、1–2 声道、44.1/48 kHz 可复制音频。两轨均满足且无编辑时用 `V A -c copy -movflags +faststart -f mp4`。单轨合格则这轨 `-c:v copy` 或 `-c:a copy`；需编码的视频用 `-vf VF -c:v libx264 -preset veryfast -crf 20 -profile:v high -level:v 4.1 -pix_fmt yuv420p -maxrate 12M -bufsize 24M`，需编码的音频用 `-c:a aac -profile:a aac_low -b:a 160k -ar 48000 -ac 2`，同样加 faststart。预览标明「极速封装」「仅转换音轨」或实际重编码原因。 |
| `mp4_chat` 微信/QQ 畅发瘦身版 | 横屏最长 1280×720，竖屏最长 720×1280，不放大小视频，保留低于 30 fps 的源帧率。`V A -vf VF -c:v libx264 -preset veryfast -profile:v main -level:v 3.1 -pix_fmt yuv420p -b:v 1400k -maxrate 1800k -bufsize 3600k -c:a aac -profile:a aac_low -b:a 96k -ac 2 -ar 48000 -movflags +faststart -f mp4`。一分钟双轨按目标码率约 11 MB，发送前显示实际文件大小。 |
| `audio_mp3` 仅提取音频 MP3 | `A -vn -c:a libmp3lame -b:a 320k -ar 44100 -ac 2 -id3v2_version 3 -f mp3`。显示「320 kbps」，输入音质决定可保留的细节。 |
| `audio_m4a` 仅提取音频 M4A | 合格 AAC-LC 且未剪辑时用 `A -vn -c:a copy -movflags +faststart -f ipod`；其余用 `A -vn -c:a aac -profile:a aac_low -b:a 192k -ar 48000 -ac 2 -movflags +faststart -f ipod`。后缀 .m4a。 |
| `gif_clip` 导出动图 GIF | 默认从 0 秒起取 5 秒、12 fps、宽 480px。时长 0.1–30 秒、帧率 1–30、宽度 64–960px，按显示宽高比计算高度。两遍均对同一个视频输入用 `-ss S -t D -i INPUT`。令 `F=fps=FPS,scale=W:H:flags=lanczos,setsar=1`。第一遍 `V -vf F,palettegen=stats_mode=diff -frames:v 1 -update 1 -f image2 PAL.png`；第二遍追加 `-i PAL.png -filter_complex "[0:V:0]F[v];[v][1:v:0]paletteuse=dither=sierra2_4a[g]" -map "[g]" -an -loop 0 -f gif`。展开 F 与流索引为实际值，临时调色板在任务私有目录。 |
| `source_copy` 原画无损封装 | `V A -c copy`。H.264 搭配 AAC 或无声时追加 `-movflags +faststart -f mp4`；其余先用 `-f matroska` 输出 .mkv。只合并所选轨道，保留原始编码。容器不支持该组合时明确报告，禁止静默重编码。此预设禁用影响画面的高级选项。 |

**高级参数。** 字段为 `maxWidth,maxHeight,videoKbps,fps,startMs,endMs,durationMs,gifWidth`。分辨率按显示比例缩入框内，边长 2–3840、取偶数；视频码率 100–50000 kbps，帧率 1–60。界面在「结束时间」「片段时长」间单选，归一化为半开区间，要求起点小于终点，超过已知时长截到片尾并显示实际值。默认 VF 依据旋转后显示尺寸及 SAR 计算 W/H，使用 `scale=W:H:flags=lanczos,setsar=1,format=yuv420p`；超帧率或指定帧率才加入 `fps=N`。隔行源先 `bwdif=mode=send_frame`。PQ/HLG 转 SDR 时先以源色彩信息作 `zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable,zscale=t=bt709:m=bt709:r=tv`，再缩放并标记 BT.709；缺少必要色彩信息或滤镜时提示可选原画。显式视频码率替换 CRF 及默认码率控制，使用 `-b:v Nk -maxrate Nk -bufsize 2Nk`（2N 为数值乘积）；超默认 H.264 level 包络时不强写低 level，预览标明自定义规格。精确剪辑对每个实际输入加 `-ss S -t D`，对所选轨重新编码，禁用对应直通。纯音频隐藏画面选项。

**进度和发布。** 按 `progress=continue/end` 成组读 stdout，`out_time_us / 1000000` 得已输出秒数，缺失时解析 `out_time=HH:MM:SS.xxx`。以有效片段秒数为分母，未知则显示已处理时长。GIF 两遍各占转换阶段的 50%。下载、转换、保存分别显示；发布前最高 99%，收到 end、退出码 0、FFprobe 验证流/尺寸/时长且发布事务完成才到 100%。校验时长允许编码填充与两个帧周期，最低容差 0.5 秒；音视频分轨与各自原料核对，记录明显漂移。

桌面拖入或一次选择多个文件 → 只读取本地普通文件并探测 → 每个文件一条预览 → 选择预设和输出位置 → 进入转换队列。Android 选取见第 7 节。写盘前检查空间；输出卷私有暂存子目录使用新名 `<jobId>-<attempt>.part.mp4` 等，记录发布意图、预期大小、哈希。验证后在同卷用拒绝覆盖的移动一次提交，再登记资产。跨卷先复制到目标卷暂存、校验再提交。崩溃后按意图对账，不把半成品列为成品。取消或失败只涉及本次任务登记的暂存件，保留原文件和已完成作品。

**错误与动作。** 两端同用下表，按结构化错误、HTTP 状态、阶段和最后才采用的上游文本匹配。展示短错误号以便查脱敏日志。

| 情况 | 用户看到的提示与动作 |
| --- | --- |
| 无效链接、站点不支持、推文没有视频 | 「没有找到可下载的视频。请复制原帖或视频播放页链接。」 |
| 404/410、作品已移除或私密 | 「这条作品无法打开。请在原网站确认它是否仍对你可见。」 |
| 需要登录、年龄确认、Cookie 过期或格式错 | 「请先在原网站用自己的账户确认能播放，再导入有效的登录信息。」导入错误定位到行号，不显示值。 |
| 浏览器锁库或无法解密 | 「读取浏览器登录信息失败。可改用本人导出的标准 Cookie 文本。」 |
| 付费限制、加密/DRM、验证码/机器人检查、地区限制 | 分别显示「作品有付费访问限制」「视频受加密保护」「网站要求人工验证」「所在地区无法播放」，停止该任务，无自动重试。 |
| 代理无效、407、PAC 失败、DNS/超时、证书失败 | 分别提示检查地址端口、代理凭据、系统代理、网络连通性或系统时间与证书；提供「测试连接」。 |
| 403/签名过期、429、站点 5xx | 签名过期刷新原链接一次；持续拒绝显示「网站未允许本次下载」。限流显示可重试时间；服务异常保留队列稍后重试。 |
| 画质或音轨消失、无声音、源不支持续传 | 「请重新选择版本」「这段视频没有音轨」「来源已变化，这一轨需要重新下载」。 |
| 空间不足、无写权、文件占用、源文件已移动 | 提示所需空间、改选可写目录、关闭占用文件或重新选择来源，保留已完成阶段。 |
| 引擎/编码器缺失、媒体损坏、未知转换错误 | 提供「修复本地工具」或「重新选择源文件」；未知错误显示失败阶段和错误号。 |
| 手机文件授权失效、通知未授权、服务超时 | 分别提供「重新选择文件」「打开通知设置」「回到应用继续」；队列保留。 |
| 配对码失效、电脑不可达、成品已移动 | 「请在电脑重新显示配对码」「请检查同一 Wi‑Fi 和联动开关」「请在电脑重新选择成品」。 |

参数依据 [FFmpeg 命令及进度协议](https://ffmpeg.org/ffmpeg.html)、[滤镜手册](https://ffmpeg.org/ffmpeg-filters.html) 和 [FFprobe 手册](https://ffmpeg.org/ffprobe.html)。

## 6. Windows 电脑端隔离引导、启动入口与成品发布

**最终目录裁决。** 第 2 节树中的 `runtime/slots`、`active.json`、`wheelhouse` 不施工。只有一个 `desktop/runtime/.venv` 和一个 `desktop/runtime/bin`。项目自带的基础解释器放 `desktop/runtime/python`；同一项目内保留 `deps/runtime-lock.json`、`deps/requirements-win64.lock`、`scripts/bootstrap.ps1`。无全局 Python 的新电脑也由同一脚本启动。

1. 双击 `desktop/打开拾影工坊.vbs`。VBS 从 `WScript.ScriptFullName` 定位目录，用 `WScript.Shell.Run` 的隐藏窗口参数 0，启动系统 PowerShell，传 `-NoProfile -STA -WindowStyle Hidden -ExecutionPolicy Bypass -File "<绝对路径>\scripts\bootstrap.ps1"`。策略参数仅作用于该进程。备用 CMD 用 `start "" /b powershell.exe -NoProfile -STA -WindowStyle Hidden -ExecutionPolicy Bypass -File "%~dp0scripts\bootstrap.ps1"` 后立即退出。正常阶段由 `runtime/.venv/Scripts/pythonw.exe` 打开 GUI；子进程用 CREATE_NO_WINDOW。首次准备及失败用中文图形进度/重试窗口，日志位于项目内。
2. 引导先取当前用户 + 项目绝对路径哈希对应的 Windows 命名互斥量，重复双击只激活已有窗口。对缓存、临时下载、pip 缓存、日志设置项目内绝对路径。脚本检查本地版本、锁摘要、文件哈希及导入能力；健康时完全跳过联网。引导解锁与 GUI 互斥量接管间用本地 Qt IPC 就绪握手，第二次启动不创建第二个调度器。
3. 缺基础 Python 时获取官方 NuGet `python/3.12.10` 的 x64 nupkg，校验相应 NuGet SHA-512，再解出 `tools/` 到固定 `runtime/python/`。此包包含 venv 和 ensurepip。用其绝对路径运行 `python.exe -m venv <desktop/runtime/.venv>`。安装用该 venv 的 `python.exe -m pip --isolated install --only-binary=:all: --require-hashes -r <锁文件>`，含 PySide6-Essentials 6.8.3、yt-dlp 2026.11.23、FastAPI 0.116.1、Uvicorn 0.35.0、qrcode 8.2 及所需传递依赖。实施时锁定各 wheel 哈希；二维码用 Qt 绘制点阵。直接安装发布的 wheel，无离线轮子仓库。[Python 的 NuGet 发行说明](https://docs.python.org/3.12/using/windows.html#the-nuget-org-packages) · [yt-dlp 发布](https://github.com/yt-dlp/yt-dlp/releases/tag/2026.11.23)
4. 静态工具锁为 Gyan 的 `ffmpeg-9.1-essentials_build.zip`，SHA-256 为 `b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd`；只部署其中同一版本的 ffmpeg.exe、ffprobe.exe 到 `runtime/bin`，另附发行许可。yt-dlp 通用 wheel 的 SHA-256 为 `e9188e0c559905f7ee05acc1ba0b6fb3f310e7565bf6dea5f62b5300e0775e35`。先取到本次唯一临时名并验哈希，再就位；失败保留可用组件，下次只补缺项。全程显式传工具路径，不改系统 PATH。工件地址和摘要随发布包固定。[Windows 静态工具发布页](https://github.com/GyanD/codexffmpeg/releases/tag/9.1)
5. 首次联网沿用系统代理，引导窗口也可单独填 HTTP/SOCKS5。系统 curl 支持手动 SOCKS5 下载；pip 显式接收代理和项目缓存参数，纯 SOCKS 环境先用同路径取得并校验 PySocks wheel，再安装其余 wheel。认证信息不进命令日志。下载断开或摘要不符时显示具体组件与重试按钮。探测 `-version`、H.264/AAC/MP3/GIF 所需编码器和滤镜后记录就绪。脚本重跑不重建健康环境。移动项目后验证 venv 基路径，需修复时先将旧环境保留为带时间戳的备份，再于固定位置重建。
6. 默认成品在 `desktop/data/downloads`，用户可改保存目录。文件名采用「清理后的标题-媒体短 ID[-编号].扩展名」，去除 Windows 禁用字符、保留名和尾点，预留路径长度，冲突递增 ` (2)`、` (3)`。用同卷、拒绝替换的 MoveFileExW 完成发布，撞名重选并重试；资产表只指向已发布文件。界面显示实际位置并可直接在资源管理器中选中。

## 7. Android 安卓端实现、权限与真机 APK 编译指南

**构建基线。** 应用 ID 为 `cn.shiying.workshop`，debug 加 `.debug`。采用 JDK 17.0.17、Gradle Wrapper **8.11.1**、AGP **8.10.1**、Kotlin Android 与 Compose Compiler 插件同为 **2.2.21**、Compose BOM **2025.06.01**、`activity-compose:1.10.1`、`core-ktx:1.16.0`。Compose UI 与 Material 3 由 BOM 管版本。使用 `SQLiteOpenHelper`、系统 SAF/MediaStore、OkHttp 4.12.0、扫码组件 `com.journeyapps:zxing-android-embedded:4.3.0`。`io.github.junkfood02.youtubedl-android:library:0.18.1` 和 `io.github.junkfood02.youtubedl-android:ffmpeg:0.18.1` 来自 Maven Central，common 随依赖传递。版本统一录入 `gradle/libs.versions.toml`。该 AGP 支持 API 36、Gradle 8.11.1、JDK 17；Kotlin 2.2.21 的支持范围覆盖该组合。[AGP 兼容表](https://developer.android.com/build/releases/agp-8-10-0-release-notes) · [Kotlin 兼容表](https://kotlinlang.org/docs/gradle-configure-project.html) · [安卓库固定版本](https://github.com/yausername/youtubedl-android/tree/0.18.1)

第 2 节中 `verification-metadata.xml` 和 `gradle.lockfile` 从施工清单取消。标准 Wrapper 四件套随源码交付。首次制备由 `android/scripts/build.ps1` 从 Gradle 官方仓库固定标签 `v8.11.1` 取得 `gradlew`、`gradlew.bat`、`gradle/wrapper/gradle-wrapper.jar`，同目录写标准 `gradle-wrapper.properties`。根地址为 `https://raw.githubusercontent.com/gradle/gradle/v8.11.1/`。Wrapper JAR 的 SHA-256 为 `2db75c40782f5e8ba1fc278a5574bab070adccb2d21ca5a6e5ed840888448046`，`distributionUrl=https\://services.gradle.org/distributions/gradle-8.11.1-bin.zip`，`distributionSha256Sum=f397b287023acdba1e9f6fc5ea72d22dd63669d59ed4a289a29b1a76eee151c6`。已有四件套直接执行 `gradlew.bat`，无需系统 gradle。[Gradle Wrapper](https://docs.gradle.org/8.11.1/userguide/gradle_wrapper.html) · [官方分发摘要](https://gradle.org/release-checksums/)

```kotlin
// android/settings.gradle.kts
pluginManagement {
    repositories { google(); mavenCentral(); gradlePluginPortal() }
}
dependencyResolutionManagement {
    repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS)
    repositories { google(); mavenCentral(); maven("https://jitpack.io") }
}
rootProject.name = "ShiyingWorkshop"
include(":app")
```

```kotlin
// android/app/build.gradle.kts 的关键配置
android {
    namespace = "cn.shiying.workshop"
    compileSdk = 36
    buildToolsVersion = "36.1.0"
    defaultConfig {
        applicationId = "cn.shiying.workshop"
        minSdk = 29
        targetSdk = 36
        versionCode = 1
        versionName = "0.1.0"
        ndk { abiFilters += listOf("arm64-v8a", "armeabi-v7a", "x86_64", "x86") }
    }
    buildFeatures { compose = true }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    packaging {
        jniLibs {
            useLegacyPackaging = true
            keepDebugSymbols += "**/*.so"
        }
    }
    buildTypes {
        debug { applicationIdSuffix = ".debug" }
        release { isMinifyEnabled = false }
    }
}
kotlin { jvmToolchain(17) }
```

应用、Kotlin Android、Kotlin Compose 三个插件由 catalog 别名应用。首版关闭 ABI splits，交付一个包含四种 ABI 的通用 APK。AGP 以 `packaging.jniLibs.useLegacyPackaging=true` 生成最终 manifest 的 `android:extractNativeLibs="true"`，验合并后结果，避免源码与 DSL 互相冲突。`*.zip.so` 是上游运行时资源，须保留原字节。不开 NDK 编译。构建脚本只为本进程设置 `JAVA_HOME`、`ANDROID_HOME`、`GRADLE_USER_HOME=android/.local/gradle-home`、`ANDROID_USER_HOME=android/.local/android-home`，并用正斜线写本机 `local.properties` 的 sdk.dir。debug 签名文件置于项目私有目录；release 用独立长期签名密钥，密码在构建时输入，不入源码和日志。准备完毕后正常与离线构建都复用 Wrapper 缓存。

国内网络优先使用当前用户选定的可用代理；Gradle 的 `systemProp.http.proxyHost/Port` 和 `systemProp.https.proxyHost/Port` 写到上述项目私有 Gradle home 的 gradle.properties，SOCKS 路由用 JVM `socksProxyHost/socksProxyPort`，二者单选。Wrapper 首次下载可在当前进程 `GRADLE_OPTS` 传同组 JVM 参数；不打印凭据。网络失败时按 Wrapper、Google Maven、Maven Central、JitPack 区分错误，恢复网络后重跑同命令。分发下载受阻时，可把同一官方 bin.zip 经已配置的代理取到 `.local/vendor`，核对上述摘要后由临时本地 Wrapper 配置指向其 file URL；保留标准发布配置。首次解析依赖联网，随后执行 `--offline --rerun-tasks` 验证缓存足够。禁止用动态版本或关闭证书检查修复网络问题。

**启动与独立引擎。** 在 Dispatchers.IO 上串行调用 `YoutubeDL.getInstance().init(applicationContext)`、`FFmpeg.getInstance().init(applicationContext)`。从 APK assets 将共享程序和已锁定的纯 Python yt-dlp wheel 准备到私有版本目录。Worker 用 `ProcessBuilder(原生目录/libpython.so, "-B", "-s", worker.py)` 加载该 wheel；FFmpeg 和 FFprobe 直接启动 `applicationInfo.nativeLibraryDir/libffmpeg.so`、`libffprobe.so`。原生 ELF 在安装器指定的可执行目录运行。按 0.18.1 源码将 `LD_LIBRARY_PATH` 设为 `noBackupFilesDir/youtubedl-android/packages/{python,ffmpeg}/usr/lib` 两个实际路径以冒号连接，`PYTHONHOME` 指向 python/usr，`SSL_CERT_FILE` 指向其中 etc/tls/cert.pem，TMPDIR 用私有 cache。先验 Python 版本、两个 `-version`、实际编码器和短片转换。此版 FFmpeg 类负责初始化，本地转码通过可执行文件传 argv；多视频结果使用共享引擎解析。[Python 运行环境源码](https://github.com/yausername/youtubedl-android/blob/0.18.1/library/src/main/java/com/yausername/youtubedl_android/YoutubeDL.kt) · [FFmpeg 初始化源码](https://github.com/yausername/youtubedl-android/blob/0.18.1/ffmpeg/src/main/java/com/yausername/ffmpeg/FFmpeg.kt)

「检查解析器更新」由用户发起。因实际 Worker 加载 wheel，更新同一 wheel 源：通过所选网络读取 PyPI 官方 yt-dlp 稳定版元数据，校验 `Requires-Python`、纯 Python wheel 文件名和其 SHA-256；私有目录暂存，试运行导入、版本及离线解析样本后，在队列空闲时切换，失败继续用随 APK 版本。界面列出当前版本及「恢复内置版」。不同时调用会更新另一份脚本的库内 `updateYoutubeDL`。原生 Python/FFmpeg 更新随签名 APK。首次安装离线即可选本地文件转码。

**Android 入口与系统行为。**

- 主 Activity 声明 `android:exported="true"` 与 `ACTION_SEND / CATEGORY_DEFAULT / text/plain` intent-filter。冷启动 `onCreate` 与热启动 `onNewIntent` 调同一处理函数，读取 EXTRA_TEXT，必要时读 ClipData 文本，提取链接并预填。相同 Intent 旋转屏幕后只消费一次；多链接展示勾选列表。「下载并保存」在预览页一键入队。文件输入使用 ACTION_OPEN_DOCUMENT、CATEGORY_OPENABLE、video/*，拓展音频场景支持 audio/*，允许多选。按返回的授权位尝试持久化 URI 读权，把流复制到私有临时文件以供 seek；源文件不改动。
- manifest 声明 INTERNET、ACCESS_NETWORK_STATE、FOREGROUND_SERVICE、FOREGROUND_SERVICE_DATA_SYNC、FOREGROUND_SERVICE_MEDIA_PROCESSING、POST_NOTIFICATIONS。Service 设置 exported=false，类型 `dataSync|mediaProcessing`。用户在可见 Activity 操作后启动前台服务，5 秒内建通知通道并 startForeground；Android 10–14 以 dataSync 处理下载和本地文件处理，Android 15+ 按下载/转码实际阶段报告 dataSync/mediaProcessing。通知显示标题、阶段、进度、暂停/取消；Android 13+ 在首次开始前解释通知权限，拒绝后仍发布法定前台通知，应用内继续显示状态。Android 15 对这两类后台服务各有 24 小时内累计 6 小时限制，`onTimeout` 保存检查点并及时 stopSelf；进程被回收后下次打开恢复队列。前台服务降低中断概率，不保证常驻。[前台服务类型](https://developer.android.com/develop/background-work/services/fgs/service-types) · [超时与恢复](https://developer.android.com/develop/background-work/services/fgs/timeout) · [系统分享入口](https://developer.android.com/training/sharing/receive)
- Android 10–15 及以上通过 `ContentResolver` 发布至主外部卷。视频写 `MediaStore.Video` 的 `Movies/拾影工坊/`，音频写 `MediaStore.Audio` 的 `Music/拾影工坊/`，GIF/JPEG 写 `MediaStore.Images` 的 `Pictures/拾影工坊/`；用户选「下载目录」时用 `MediaStore.Downloads` 和 `Download/拾影工坊/`。插入 DISPLAY_NAME、正确 MIME_TYPE、RELATIVE_PATH、IS_PENDING=1，持久化 URI，流式复制并核对大小/哈希，关闭句柄后改 IS_PENDING=0，记录实际名称和 URI。用任务短 ID 识别崩溃时本应用创建的 pending 行，重试只接管本任务行。普通相册在发布完成后才可见。选取其他应用作品使用 SAF，保存自产媒体无需全盘权限或旧式存储模式。[MediaStore 共享媒体](https://developer.android.com/training/data-storage/shared/media)
- 手机代理与 Cookie 均按第 4 节执行；「手机处理」是默认目标，访问相册和转码不依赖电脑。「扫一扫」仅在使用时申请 CAMERA，拒绝可手填电脑地址，相机声明为可选硬件。用户关闭局域网功能不影响本地任务。

**编译和真机兜底。** 从项目根目录执行以下 Phase 3 命令；`build.ps1` 负责本节环境与签名配置。将 Android SDK 的 `platform-tools/` 加入 PATH 后可运行下面的 `adb` 命令。第 9 节列出实机通过条件。

```powershell
.\android\scripts\build.ps1 -Variant Debug
.\android\scripts\build.ps1 -Variant Release
.\android\scripts\verify-apk.ps1 -Apk .\android\app\build\outputs\apk\release\app-release.apk
$adb = 'adb'
& $adb devices -l
& $adb install -r .\android\app\build\outputs\apk\release\app-release.apk
& $adb shell am start -n cn.shiying.workshop/.MainActivity
& $adb shell getconf PAGE_SIZE
```

构建脚本在 android 内调用 `gradlew.bat --no-daemon :app:assembleDebug` 或 `:app:assembleRelease`。验包脚本使用 SDK 36.1.0 的 `apksigner.bat verify --verbose --print-certs APK`、`aapt.exe dump badging APK`、`zipalign.exe -c -P 16 -v 4 APK` 和 `apkanalyzer.bat manifest print APK`，并枚举 APK 中每个目标 ABI 的 libpython、libpython.zip、libffmpeg、libffmpeg.zip、libffprobe。遇 INSTALL_FAILED_NO_MATCHING_ABIS 对照 `adb shell getprop ro.product.cpu.abilist` 重验打包清单；签名冲突保留原安装与数据，使用分开的 debug ID 或原签名。能安装却报 ENOENT/EACCES 时先验合并 manifest、nativeLibraryDir 和依赖库目录。16 KB 页设备还须检查实际 ELF 的 PT_LOAD 对齐，含运行时 ZIP 内的依赖；zipalign 仅验 APK 布局。若上游二进制或编码器不满足，定位到 ABI/库名，换入经核对的同 ABI 兼容配套工件并重跑同一验包和真机短转码；不得降低系统安全策略或把一次编译通过当作兼容证明。[Android 16 KB 页适配](https://developer.android.com/guide/practices/page-sizes)

## 8. 局域网双端联动契约（可选增强）

**最终裁决。** 桌面设置中的「允许手机连接」默认关闭；开启后选一个处于 Windows 专用网络的 Wi‑Fi/以太网 IPv4 地址，仅绑定该地址，默认端口 8765。示例基址为 `http://192.168.1.20:8765/api/v1`。第 2、3 节中涉及证书、固定公钥指纹和发现服务的部分以本节为准，不建立自签 TLS、证书模块或全网扫描。通过电脑屏幕上的二维码扫一扫，或手填 IP:端口与配对码。电脑端和手机端分别保留 server/pairing/library 与 PairingClient/AssetTransfer 模块即可。

只接受同一物理接口直连子网的 RFC 1918 地址，依据真实 TCP 对端判断，不信任转发头。网络变为公用、网卡地址改变或开关关闭时立即停止监听并断开流。端口占用时请用户改端口；不自动开放公网防火墙、端口映射或反向隧道。手机仅接受同一局域网的 IP 字面量。Android 对此 HTTP 客户端允许明文流量，应用层严格验证目的地址、端口与配对记录，关闭跟随重定向及应用层代理。界面提示「仅在可信家庭网络开启，配对码、令牌和视频通过局域网明文传输」。如 VPN 阻断局域网，报告具体连通失败。

电脑点击「显示配对码」后，用安全随机数生成含前导零的 6 位数字，120 秒有效，最多尝试 5 次，成功一次或重新生成即失效。二维码格式为 `shiying://pair?v=1&host=192.168.1.20&port=8765&code=012345`，只在本机生成。手机提交后换取 32 随机字节的 base64url Bearer Token，电脑只保存其 SHA-256 摘要，手机加密存于本机，有效期 30 天。桌面可逐设备撤销；关闭联动结束当前连接，撤销设备后原令牌立即返回 401。请求、二维码和诊断日志都不记录凭据。

| 方法与路径（相对 /api/v1） | 请求与成功响应 |
| --- | --- |
| `POST /pair` | JSON `{"code":"012345","deviceName":"我的手机"}` → 201，返回 `deviceId,token,expiresAt,apiVersion`。仅此接口允许无令牌；错误/过期 403，尝试超限 429。 |
| `POST /jobs` | Bearer + `Idempotency-Key: <UUID>`，请求 `{"urls":["https://x.com/i/web/status/123"],"presetId":"mp4_hd","quality":"best","audio":"original","cover":"preview","advanced":{}}` → 202，返回 `batchId,sourceIds,state`。URL 上限 100 个，例中 123 仅示意。相同设备、键和内容重放时返回原批次；同键不同内容返回 409。支持第 5 节所有预设，参数按契约校验。 |
| `GET /jobs?batchId=…`、`GET /jobs/{jobId}` | 200，返回本设备提交批次的状态快照或单任务，含阶段、字节量、进度、错误码和已发布 assetId。父项解析完再列子项。 |
| `POST /jobs/{jobId}/actions` | `{"action":"pause"}`，允许 pause/resume/cancel/retry，仅限本设备任务；202 返回新状态，状态冲突 409。 |
| `GET /assets?cursor=…&limit=30` | 列出电脑成品库已发布的视频、音频、GIF 与封面。返回 `items[{id,name,mime,sizeBytes,durationMs,sha256,createdAt}],nextCursor`，最大每页 100 项；仅给资产 ID 和元数据。 |
| `HEAD /assets/{id}/content`、`GET /assets/{id}/content` | 查库定位到已登记成品。整文件 200，合法单段 Range 返回 206、Content-Range、Accept-Ranges、Content-Length，越界 416。ETag 为带双引号的内容 SHA-256。手机用 Range/If-Range 续拉，流式落私有临时件，核对大小与 SHA-256 后按第 7 节保存相册。 |
| `GET /events` | Bearer，`text/event-stream`。每条 `id: <事件序号>`、`event: job`、`data: {"jobId":"…","attempt":1,"state":"downloading","percent":45}` 后接空行。每 15 秒心跳，重连带 Last-Event-ID。游标早于保留事件时发 `event: reset`，手机重取快照。按设备过滤任务事件。 |

除配对外统一用 `Authorization: Bearer <token>`，错误体 `{"code":"…","message":"中文提示","retryable":false}`。无效认证 401、越权 403、资产不存在 404、参数错误 422。禁止接口接收磁盘路径、Cookie、代理参数或 FFmpeg 原始参数。采用 JSON 且不开放跨来源网页调用。手机推送的下载地址及各次跳转、清单与分片必须走第 4 节网络策略；拒绝本机、私网、链路本地及保留地址等目标，校验解析结果并将连接绑定到已核准的地址，保留原站 Host/SNI。通过代理提交的远端任务也须能保证此目标限制，无法确认时报错。拉取中途超时保留已收部分；只有完整校验后的作品进入手机相册。

## 9. 分阶段施工清单与验收标准

**执行顺序。** Phase 2 先完成电脑独立使用与共享内核，冻结 v1 契约和可重放的离线样本；Phase 3 先打出能安装、能跑原生工具的最小 APK，再接手机完整流程，最后联调局域网。以下命令是下一阶段要实现并执行的验收入口。每次验收使用新建的运行编号目录，留存脱敏输入说明、版本、哈希、输出媒体参数、失败原因和用时。

### Phase 2 · 电脑完整落地

| 工序 | 交付和通过门槛 |
| --- | --- |
| ① 隔离启动与界面 | 交付 `desktop/打开拾影工坊.vbs`、`备用启动.cmd`、`scripts/bootstrap.ps1`、依赖锁和中文窗口。新目录首次可引导，重复启动复用单一 venv、无黑框常驻、只有一个窗口/调度器。准备好后断开公网仍能启动并转换本地文件。 |
| ② 共享媒体内核 | 交付 shared 下的预设/错误/事件/接口契约、解析下载、探测转换和测试夹具。用自制 H.264/AAC 横屏、竖屏旋转、异码视频、无声动图、双音轨和分轨素材跑全部六个预设。FFprobe 核实编码/容器、尺寸、选中音轨、时长；兼容素材断言走 copy，抽取轨道的解码校验和一致；MP3 约 320 kbps，GIF 起止、宽度、循环和帧率正确。 |
| ③ 队列和文件可靠性 | 交付调度器、SQLite、持久化检查点、拖入和发布。离线回环 HTTP 测试站提供直链、无加密 HLS、支持/拒绝 Range、限流和加密拒绝样本，测试入口显式隔离回环许可。验证网络中断、进程终止后恢复、取消/重试、同名和磁盘写入失败。已有文件哈希不变，下载可续时不重复取已验部分，媒体库中无半成品，拒绝样本密钥命中数为 0。 |
| ④ 真实入口验收 | 经桌面 GUI 测 X 单视频、多视频、无声动图各至少 1 例，逐条对原帖数量、最佳可用画质及声音。以合法授权样本验证 Cookie 可选导入和失效提示。另各测 Bilibili、YouTube 的公开可播放样本、视频直链、HLS VOD。覆盖系统代理、手动 HTTP/SOCKS5、错误端口与一键测速；勾选不同画质、音轨和封面。记录样本日期、站点结果及实际成品参数。无法访问或遇验证时单列阻塞，真实成功率只统计实际下载并验证的样本。 |

```powershell
.\desktop\scripts\bootstrap.ps1 -PrepareOnly
& .\desktop\runtime\.venv\Scripts\python.exe -m unittest discover -s shared\tests
& .\desktop\runtime\.venv\Scripts\python.exe -m unittest discover -s desktop\tests
.\desktop\scripts\verify-offline.ps1
.\desktop\scripts\verify-live.ps1 -CasesFile .\desktop\data\private-live-cases.json
& .\desktop\runtime\bin\ffprobe.exe -v error -show_format -show_streams -of json $sampleOutput
```

`-PrepareOnly` 只准备依赖并返回退出码。`private-live-cases.json` 由执行者在本地选择授权链接后建立，保存用例类型、URL 与预期条数，凭据从应用密钥库读取。`$sampleOutput` 取验收报告中具体成品路径。离线脚本和真实脚本分别写入新建的 `desktop/data/evidence/<运行编号>/`；自动检查、实际 GUI 操作、微信/QQ/剪映导入或播放分别标记。缺目标应用时记录该项未验证，保留可复测成品。

### Phase 3 · Android 完整落地、打包及联调

| 工序 | 交付和通过门槛 |
| --- | --- |
| ① 编译、签名与安装 | 交付 android 工程、标准 Wrapper、catalog、三个 PowerShell 脚本及 `app/build/outputs/apk/debug/app-debug.apk`、`app/build/outputs/apk/release/app-release.apk`。Gradle 构建成功，校验签名、包名、min/target SDK、ABI、原生库提取标志及 APK SHA-256，留证于 `android/.local/evidence/<运行编号>/`。用本机 ADB 安装签名 release，启动中文界面，真机执行 Python/FFmpeg/FFprobe 并导出首个可播放短片。 |
| ② 电脑关机的独立验收 | 在手机正常联网、电脑联动关闭且电脑关机的条件下，通过 X 分享入口冷/热启动各一次，完成单视频、多视频、动图、一个主流网页、直链及 HLS 下载。验证系统 VPN/代理和手动 HTTP/SOCKS5、更换音轨/清晰度、可选 Cookie、通知进度、切后台、手动暂停及中断恢复。再关闭外网，本地多选视频跑六个预设并查看相册/音乐/下载目录，校验实际 URI、时长、内容和原文件。 |
| ③ 系统版本与真机边界 | 最少一台 Android 10+ 实体手机完成上述端到端；另覆盖 API 29、33、35 的存储、通知拒绝、服务时间限制分支，可用测试设备/模拟器补齐并标明设备类型。记录实际 ABI 和页大小；声称支持 16 KB 真机前须在该配置上装包、初始化并转码。未覆盖的设备配置逐项列出。 |
| ④ 同一局域网实测 | 电脑手动开启联动。手机扫码和手填各完成一次配对，向电脑推送两项，验证 SSE 断线恢复、重复提交只建一批。手机浏览电脑成品、断开再以 Range 拉回相册，文件 SHA-256 与电脑一致。错码、过期、重用、撤销令牌均被拒，关闭开关后端口停止监听。 |

```powershell
.\android\scripts\build.ps1 -Variant Debug
.\android\scripts\build.ps1 -Variant Release -Offline -RerunTasks
.\android\scripts\verify-apk.ps1 -Apk .\android\app\build\outputs\apk\release\app-release.apk
Get-FileHash .\android\app\build\outputs\apk\release\app-release.apk -Algorithm SHA256
.\android\scripts\verify-device.ps1 -Serial $deviceSerial -Apk .\android\app\build\outputs\apk\release\app-release.apk
```

先按第 7 节在线构建过 release 以备全该变体依赖，再做上面的离线重构建。`$deviceSerial` 从 `adb devices -l` 选择已授权设备。真机脚本对指定设备做 install -r、启动、版本与页大小查询，并以 `adb shell am start -a android.intent.action.SEND -t text/plain --es android.intent.extra.TEXT <授权链接> -n cn.shiying.workshop/.MainActivity` 检查分享入口；另从真实 X 分享菜单操作一次。电脑关机的场景在手机本地记录结果，重新连接后汇总。以签名 APK 路径和摘要、设备安装结果、独立保存到相册的成品及局域网两端一致的文件摘要作为最终交接证据。
