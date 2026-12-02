# 智能体三动作工具

在现有工具宿主使用 Python 3.10 以上和 `httpx`。在宿主环境设定 `SHIYING_URL` 和 `SHIYING_BOT_KEY`，其中前者是引擎的服务根地址，后者是在管理台签发的机器人小钥匙。工具目录放在宿主的 Python 导入路径中。

```powershell
python -m pip install "httpx>=0.28,<1"
$env:SHIYING_URL = 'http://127.0.0.1:8766'
$env:SHIYING_BOT_KEY = '<机器人小钥匙>'
```

把 `tools.json` 的三个定义注册到宿主，按工具名调度 `tools.py` 里的函数。`inspect` 适合先确认标题、时长和候选条目。`deliver` 返回订单，可传 UUID `idempotencyKey` 供宿主在同一请求重试时复用。`job` 默认查状态，传 `action="cancel"` 取消订单。

```python
from tools import deliver, inspect, job

handlers = {"inspect": inspect, "deliver": deliver, "job": job}

def dispatch(name, arguments, session_job_ids):
    if name == "job" and arguments["job_id"] not in session_job_ids:
        return {"error": "当前会话没有该订单。"}
    receipt = handlers[name](**arguments)
    if name in ("inspect", "deliver") and receipt.get("jobId"):
        session_job_ids.add(receipt["jobId"])
    preview = receipt.get("preview") or {}
    assets = (receipt.get("result") or {}).get("assets", [])
    # 宿主在这里用自己的文件发送能力处理 assets。
    metadata = preview or (assets[0] if assets else {})
    return {"jobId": receipt.get("jobId"), "state": receipt.get("state"),
            "title": metadata.get("title"), "durationSeconds": metadata.get("durationSeconds"),
            "errorCode": (receipt.get("error") or {}).get("code")}
```

会话隔离由宿主维护。共用小钥匙时，宿主还应为各会话设置自己的 `callerId`，并按上例核对订单归属。宿主将派单回执中的 `localPath` 或 `downloadUrl` 交给已有发送逻辑。跨机提取时只向配置的引擎 origin 发送 Bearer，禁止跟随重定向，按回执检查长度与 SHA-256。上例返回给模型的内容只有业务字段。
