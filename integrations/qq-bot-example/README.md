# QQ 群视频交付示例

需要已有的 OneBot v11 服务和 Python 3.12。适配器用正向 WebSocket 的 `/event` 接收消息、用 `/api` 发送视频并等待回执。将 OneBot 的群消息上报格式设为数组或 CQ 字符串。[OneBot 正向 WebSocket](https://github.com/botuniverse/onebot-11/blob/master/communication/ws.md)

1. 启动拾影工坊引擎并开启 Web 管理台。同机可用 `http://127.0.0.1:8766`，跨机选择适配器可达的局域网地址或 HTTPS 地址。在管理台签发一枚备注为「QQ群」的小钥匙。
2. 在运行适配器的 PowerShell 会话里安装依赖、设置地址和测试群。`ONEBOT_WS` 写服务根地址，脚本会添加 `/event` 和 `/api`。

   ```powershell
   python -m pip install "httpx>=0.28,<1" "websockets>=15,<17"
   $env:SHIYING_URL = 'http://127.0.0.1:8766'
   $env:SHIYING_BOT_KEY = '<机器人小钥匙>'
   $env:ONEBOT_WS = 'ws://127.0.0.1:3001'
   $env:ONEBOT_TOKEN = '<OneBot 访问令牌>'
   $env:ONEBOT_GROUPS = '123456789,987654321'
   python integrations/qq-bot-example/bot.py
   ```

3. 在启用的测试群里发一条短视频链接，再以新消息发一次相同链接。确认两次都以视频消息回复，在管理台的实时总览确认第二单增加了「复用」。

## 同机与跨机

- 同机模式要求 OneBot 能用本地文件 URI 读取引擎成品目录。群消息内容是 OneBot 上传的视频。
- 当引擎在另一台机器时，在启动前设置 `$env:SHIYING_REMOTE = '1'`。适配器向配置的引擎取文件并校验字节数和 SHA-256，再把临时文件交给同机 OneBot。收到发送回执后清理副本。OneBot 若部署在第三台机器，需要接入该服务已有的媒体上传能力。
- 401 时检查小钥匙是否有效、地址是否正确。429 时按接口的 `Retry-After` 等待。视频超时长时发一条更短的单视频链接。发送失败时检查 OneBot 进程或容器内能否打开对应成品目录，以及是否支持文件 URI 视频段。[OneBot 视频段](https://github.com/botuniverse/onebot-11/blob/master/message/segment.md#短视频)
